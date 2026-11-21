# R17 — the branch reviewed as one pull request

Scope covered: `git diff f15ce2c..HEAD` of `src/`, `scripts/`, `deploy/`,
`.github/`, `tests/helpers.py`, `test_pipeline.py`, `pyproject.toml`,
`uv.lock` (packages only), `.env.example`, `.gitignore`, read hunk by hunk and,
for the changed functions, whole in context: `core/notify.py`, `core/llm.py`
(`_word`, `_flag`, `_reason`, `_section`, `parse`, `_json_call`),
`core/dedup.py`, `core/pipeline.py`, `core/niches.clean`, `core/config.py`,
`core/store.py` (`_parsed`, payments, `_hears`, `forget`/`footprint`,
`record_delivery`, `order_by_hash`), `delivery/telegram.py` (`alert`,
`_alert_to`, `_unheard`, `_owed`/`_tell`/`_tell_later`, `_lost`, `_stuck`,
`_nobody_subscribed`, `_send_row`, `outbox_loop`, `_settled`, `cb_pitch`,
`/forget`, `cmd_user`), `delivery/outbox.py` (whole `Sender`),
`delivery/heartbeat.py`, `delivery/billing.py` (whole), `delivery/account.py`
(`Pace`, `_kept_from`), `__main__.py`, `sources/telegram/` (adapter and
store), `sources/mail/adapter.py`, `sources/reddit|hn|boards` alert paths,
`scripts/deploy.sh`, the units, CI. History: `git log f15ce2c..HEAD` (145
commits: 78 fixes, 50 `docs(review)`, 19 merges), every commit's subject,
trailers, finding IDs and whether it carried a doc. I1 and I2 were skimmed
first and are not repeated; the third wave (W3-A..F, after I1/I2's base
8f71055) got the closest reading. Self-check green at HEAD (run here).
Repros in
`/tmp/claude-0/-home-user-tg-parser/07046903-e027-55b9-ab42-9bbcb2d5205c/scratchpad/r17/`
(`boot.py` sets up the self-check's environment).

Not covered: the money path as scenarios (R14), security of the added code
(R13), mutation strength of the new checks (R15), docs and texts drift beyond
what a commit left behind (R16); `tests/test_*.py` beyond the helpers and the
parts a finding needed; `scripts/backup.py` and `test_ops.py` beyond a skim
(I2 ran them).

## Findings

### R17-001 [P2] The money path's alerts are said once and dropped when no admin is reached, unlike every other loss the branch keeps
- **Where:** `src/tgparser/delivery/billing.py` `_trouble` (closes the invoice `failed`, then `alert`), `_watch_reads` (`_unread["told"] = True` before the alert), `open_invoice` (`invoice_not_made`), `settle`; `billing.alert` typed `Callable[[str], Awaitable[None]]` and wired to `telegram.alert` (telegram.py `billing.alert = alert`), whose bool every billing caller drops.
- **Category:** reliability
- **What:** The rule the branch built (core/ and sources/ CLAUDE.md, bot.md): an alert that reached no admin is kept and tried again until one did — `notify.Owed`, the outbox's `_tell`, Reddit's `reddit_lost`. Billing was not brought along. `_trouble` closes the invoice in the same pass, so a pass never finds it again; `_watch_reads` marks the "reads keep failing" alert told before sending it, so it is not repeated until the reads recover and fail for UNREAD again.
- **Scenario:** Heleket answers `wrong_amount` on an underpaid invoice in a minute Telegram's API errors, or while `ADMIN_IDS` holds only an admin who has not opened the bot yet (I2-010's case). The payer gets the queued notice; the admins get nothing, ever: the row is `failed` and the next passes say nothing. A revoked Heleket key: one alert after ten minutes; if it does not get through, silence while no payment settles (the heartbeat does not watch billing).
- **Evidence:** `scratchpad/r17/money_alert.py`: `after pass 1: failed alerts tried: 1 told: False` / `after 3 more passes with an admin reachable: alerts tried: 1`.
- **Fix:** wire `billing.alert` to the bot's kept alerts (the one keeper of R17-002, today `telegram._tell`) and type it `Awaitable[bool]`; in `_watch_reads` set `told` from what the alert returned. Effort: S.
- **Confidence:** reproduced

### R17-002 [P2] One contract, five keepers: "kept until an admin got it" is written five ways, and they have drifted (the outbox's copy does not start its waits over; the mailbox's health alert floods the log)
- **Where:** `core/notify.py` `Owed` (HN, boards' lost listings, mail's unsigned alert, the Telegram reader); `delivery/telegram.py` `_owed`/`_owed_retry`/`_tell`/`_tell_later`/`ALERT_AGAIN` (outbox losses, `_stuck`, `_nobody_subscribed`); store flags put back on failure (boards `told`/`alerted`, Reddit `reddit_lost.told`); module globals set only once told (mail `_alerted_at`, `_li_alerted`); billing none (R17-001).
- **Category:** maintainability (hides real bugs)
- **What:** The same behaviour — keep, oldest first, try again later at `notify.AGAIN`'s pace, start over once one got through — exists as separate code, written by different fixers in the same night (e0cfe71 Owed, e7a24c2 `_tell`, 8b3d0d1 mail flags, a6dd82b the pace bolted onto two of them). Already apart:
  - (a) `_tell_later` keeps its step after everything owed got through. A new loss that then reaches nobody waits out the old step — up to an hour — where `Owed` starts over at 60 s.
  - (b) Both pop the text before awaiting `alert` and put it back only on `Exception`: a `CancelledError` mid-send (`/off` of the source, which keeps its `Owed` across runs; the process stopping) drops it. `_tell` puts back on a `False` only.
  - (c) The flag-based ones have no pace: mail `_health` tries at every cycle, and its text carries the failure count (`{_fails} ошибок подряд`), so `alert`'s `_unheard` never recognises it — with no admin reachable and the mailbox down, every 60 s cycle logs the alert whole at ERROR and takes another of `_unheard`'s 100 slots: I2-010's symptom, left for the one alert it did not route through `Owed`. Boards and Reddit try at every poll too (their texts are stable, so one WARNING a poll).
  - (d) Three `_tell`s with three meanings: Reddit's sends now and says whether it went, the reader's builds the chats alert from its store, the bot's keeps.
- **Scenario:** (a) admins unreachable for an hour (the ladder reaches 3600 s), then reachable — the owed alerts go — then a two-minute Telegram blip during which a card is given up on: that loss is retried after up to an hour, not a minute. (c) as above: `/logs` (300 lines) is all the same mailbox alert after five hours.
- **Evidence:** `scratchpad/r17/tell_pace.py` (ALERT_AGAIN patched to 0.05, 0.1, 3.0 s): `tries of loss 3 in the second after it: [(0.4, 'loss 3', False)]`, `retry task still the old one: True`, next try at `3.15` s, where an `Owed` would try at 0.45 s. `scratchpad/r17/mail_health.py`: `alert tries logged whole at ERROR over 8 cycles: 6`, `_unheard entries: 6`.
- **Fix:** one keeper. `notify.Owed` gets what `_tell_later` adds — an optional retry task held on the object, its step reset when everything got through — and puts the text back in a `finally` unless told; an injectable clock as `Pace` and the outbox have (the checks patch `notify.time` today). telegram.py keeps one `Owed` for the outbox and billing and drops `_owed`, `_owed_retry`, `_tell_later`, `ALERT_AGAIN`. The stores' flags stay where a restart must not forget (Reddit) but take their pace from `notify.AGAIN`; mail `_health` keeps a stable first line (the count on a line `_unheard` does not key on, or through an `Owed`). Rename the reader's and Reddit's `_tell`. Effort: M.
- **Confidence:** reproduced (a, c); high (b, d)

### R17-003 [P2] `docs/review-2026-11/` would go to `main` with the branch: the open findings with where and how, in a repo that may be public
- **Where:** `docs/review-2026-11/` (24 files, 560 KB, 50 `docs(review)` commits); REPORT.md item 13 ("можно оставить как историю или удалить").
- **Category:** security / ops
- **What:** BACKLOG.md lists every finding still open with its place in the code and links to the finding files, which carry scenarios and repro paths; R13's open P1 (an encoded word in Authentication-Results passes a forged forum or LinkedIn letter) will join them when its file is committed. REPORT, PLAN, STATUS, BACKLOG are in Russian, against "code, comments, docs and commits are in English"; the findings point at `/tmp` scratch files nobody else has; no code or doc index reads the folder.
- **Scenario:** `origin` is `github.com/nightloom-dev/tg-parser`, and the heartbeat's User-Agent names that address to every monitor it pings. If the repository is public, the push that opens the bot to strangers also publishes the list of what is still exploitable in it, with directions.
- **Evidence:** `git remote -v`; `BACKLOG.md` sections «Безопасность», «Биллинг».
- **Fix:** keep the review on a branch or tag of its own (`review/2026-11`) and remove the folder from what merges. If the repo is public, rewrite a copy of the branch so the folder is in none of main's history — `git filter-repo --path docs/review-2026-11 --invert-paths` on a fresh clone, under a new branch name; the review-only commits drop out by themselves — and merge that. If the owner's launch checklist is to live in `docs/`, it goes there in English. Effort: S.
- **Confidence:** high (contents); plausible (that the repo is public — the owner knows). P1 if it is public.

### R17-004 [P3] Owed alerts are kept one message per loss, without bound or merging: after an outage the admins get one alert per lost card and per lost setup sample
- **Where:** `delivery/telegram.py` `_lost` → `_tell` (one per order, and one per non-broadcast batch: every user's `sample:`, every `plan:` notice); `notify.Owed._texts`; `_tell_later`.
- **Category:** ops
- **What:** An outage of the box's network or of Telegram longer than `outbox.BACKOFF`'s sum (about 42 minutes) gives up on every card due, and each first loss of an order or batch appends one alert to the outbox's list. Nothing caps it or folds it; when Telegram is back the list goes out one message at a time to every admin, at Telegram's per-chat pace, flood waits slept inside `_send_strict`.
- **Scenario:** an hour without network at a few dozen orders an hour plus a few setups: dozens of «Не доставлено» in a row, each with the same `why`.
- **Fix:** on a retry, fold what is owed of one kind into one message («Не доставлено: N карточек - #a, #b … и ещё K: <why>»), or cap the list and count what was cut. Effort: S.
- **Confidence:** high

### R17-005 [P3] History as it stands, and how to merge it given that a push to main deploys
- **Where:** `git log f15ce2c..HEAD`
- **Category:** ops
- **What:** 145 commits: 78 fixes, 50 `docs(review)` interleaved with them, 19 merges whose subjects run to 231 characters; three merges (97b8522, b9a6a60, fb5bb52) keep git's `# Conflicts:` lines under their trailers. Every commit has both trailers; every fix subject follows `fix|feat(scope): …` and names its finding IDs in the body (e97d7ee names none, the rest do). `origin/main` is still `f15ce2c`, so a plain `git merge` fast-forwards: every intermediate merge lands on main's first-parent line as if each had been deployed, none of which ran on the box.
- **Fix:** after R17-003: `git merge --no-ff` into main, one commit with a short subject (`merge: pre-launch review fixes`) and the owner's checklist in the body. Not a squash: the 78 fix commits carry the finding IDs and the why in their bodies, and a bisect needs them apart. One push is one deploy and `git revert -m 1 <merge>` one undo. Push at a quiet hour with someone on `journalctl -u tgparser` — the first deploy still runs the old `deploy.sh` (3 s check, no rollback; REPORT item 7). The `# Conflicts` lines only if history is rewritten anyway (R17-003). Effort: S.
- **Confidence:** high

### R17-006 [P3] Leftovers of the parallel work, and helpers written twice
- **Where / What:**
  - `tests/test_telegram_source.py:623`: `hasattr(notify, "AGAIN")` with a `contextlib.nullcontext()` fallback — written while another fixer was adding `AGAIN`; it exists, patch it directly.
  - `telegram.ALERT_AGAIN = notify.AGAIN`: an alias kept for the checks to patch (goes with R17-002).
  - `billing.alert`'s type and `_no_alert` returning None while the wired alert returns a bool (R17-001); `billing._unread: dict = {"since": None, "told": False}` — an untyped dict as state beside plain globals.
  - Boards wrap `notify.alert` in `try/except Exception` though its contract is now "never raises"; Reddit's `asyncio.wait_for(notify.alert(text), ALERT_TIMEOUT)` can cut an alert that is paging through its plain-text fallback, and the pages sent go again with the retry.
  - `"chat not found" in str(exc).lower()` twice (`outbox.Sender._one`, `telegram._alert_to`); "the next of a schedule, the last for as long as it lasts" (`X[min(n, len(X) - 1)]`) three times (`Owed.tell`, `_tell_later`, `Sender._refused`).
  - The environment scrub driven by `.env.example` twice, the same regex and conditions (`test_pipeline.py`, `scripts/screens.py`); the lock file's name `db_path + ".lock"` twice (`__main__._only_one`, `scripts/replay._bot_runs_on`).
  - `pipeline._journal` stores `raw` beside `answer` for every stage-2 answer, the same object but for the reason's and section's spelling: the stage-2 part of every journal row twice, for JOURNAL_DAYS; and `_json_call` deep-copies every answer, stage 1's batches too, for it. Store `raw` only when it differs from `answer`.
  - The new module caches are not reset by the checks' helpers (`forget_users`/`nobody`): `account._kept` (fresh for 60 s, longer than the whole self-check), `account.pace.seen`, `telegram._owed`/`_unheard`, `billing._late_seen`/`_unread`, `mail._owed`/`_cut`. A check that reuses a user id and counts `/me`'s "kept" after another did gets the other's numbers; nothing fails today.
- **Category:** maintainability
- **Fix:** as listed; one helper each for the duplicates. Effort: S.
- **Confidence:** high

### R17-007 [P3] `telegram.py` passed 4000 lines, with the alert machinery inside it
- **Where:** `src/tgparser/delivery/telegram.py` (3715 → 4008 lines), `core/store.py` (2588 → 2823)
- **Category:** maintainability
- **What:** The branch put a second subsystem into the bot module: `alert`, `_alert_to`, `_LINK`, `_unheard`/`UNHEARD`, `_owed`/`_tell`/`_tell_later`, beside the older `_settled`/`_report_retry`/`_settle_later` retry of the same shape, and `/forget` (100 lines) at the end. `store.py` gained `forget`/`footprint`/`_erase_chat`. No function grew past 75 lines (`mail.examine` 53 → 73, `_grown_before` 71), so the size is in the modules.
- **Fix:** after R17-002, move the admins' alerts — `alert`, the plain-text fallback, the one keeper, the broadcast report's retry — to `delivery/alerts.py`, wired as `telegram.py` wires `billing`; nothing else needs to move before launch. Effort: M.
- **Confidence:** high

## Checked and found sound

- **Dependencies point inwards.** The branch's only core additions are `notify.Owed`/`AGAIN` (imports `time`, `typing`) and store/llm/dedup code with no platform import; `test_core_never_imports_a_platform` passes. Sources reach the bot only through `notify`.
- **No new dependency.** `pyproject.toml`'s list is unchanged but for `aiohttp>=3.14.4`; `uv.lock` moves aiohttp 3.14.3 → 3.14.5, certifi, and yarl 1.24.5 → 1.25.1 (aiohttp's, unnamed in 6483f37's message).
- **Mailbox read-only.** The new fetch is `(RFC822.SIZE BODY.PEEK[]<0.N>)` under EXAMINE; `mailprobe.py` and `dump_all.py` keep `select(readonly=True)` and now verify TLS like the adapter.
- **Nothing secret in logs.** `HEARTBEAT_URL` is never formatted into a line (only exception class names); `_only_one` prints a pid; `/forget` logs the admin's id and counts; the alerts logged whole when unheard carry no token or letter body.
- **Texts.** An AST scan of every non-docstring string constant in `src/` (`scratchpad/r17/dashes.py`) finds no long dash the branch added; the hits are log lines and pre-existing texts. New user texts exist in both files (the self-check's `test_lang` passes).
- **Settings.** `MAIL_FORUM_DKIM`, `DEDUP_HASH_WINDOW`, `HEARTBEAT_URL`/`EVERY`, `BACKUP_DIR`/`KEEP`/`COMMAND` are in `.env.example` with comments; `REPLAY_DB`, `TG_DUMP_SESSION`, `SERVICE` are the scripts' and documented there and in operations.md.
- **Tasks and shutdown.** Every task the branch creates is held and ended: the outbox's in `flying` (cancelled in `_land`, a done-callback that reads each exception), `_owed_retry` in a global (cancelled by `asyncio.run` at exit), aiogram's polling in `_polling` (stopped, its handlers waited for, then the session closed last in `serve`), the reader's four loops in a `TaskGroup` with `AccountDown` lifted out of the group. `asyncio.to_thread` runs only `examine`, `_signers_of` and `_skipped`, none of which touches the database.
- **Transactions.** `forget` (with `footprint` inside it), `payment_close` with its notice, `pay` with `_hears`, `record_delivery`'s new early return each run in one `with _db:`; `tg_store`'s new functions use the file's own execute-and-commit style; `install()`'s ledger seed and ALTERs commit once.
- **Global state.** `_unheard` is bounded (100), `_late_seen` pruned to the invoices still late each pass, `_kept` swept of entries past KEPT_FRESH on each count, `Pace.seen` swept once a minute, `_parsed` replaced by each `active_users()`, `_cut` cleared on a new baseline and drained once counted. (Their reset between checks: R17-006.)
- **Outbox.** A write refused after Telegram took a message holds every send (`hold`), retries only the write, carries `unwritten` across a sender crash (`outbox_loop`), and settles a broadcast's last row when its write finally goes; `outbox_done` on a row `/forget` deleted mid-flight is a no-op, so nothing is counted twice.
- **Time.** Wall clock for what is stored or compared with stored times (`store.now()`, `time.time()`, the outbox's `Clock`, which the heartbeat compares against `time.time()` correctly), monotonic for in-memory waits (`Owed`, `Pace`, `_kept`); only `Owed` has no injectable clock (R17-002). The "once a day" marks are of different things (in memory `_unsent_told`, the mailbox's per-forum tally in `mail_state`, boards' flags) and need not be one.
- **Function size.** No function grew past 75 lines (`examine` 53 → 73, `_grown_before` new at 71); the growth is in the modules (R17-007).
- **Merge resolutions.** `git show --cc` of 97b8522 (docs/operations.md), b9a6a60 (texts_en.py), fb5bb52 (tests/test_stats.py): both sides kept, correctly. The 16 other merges had no conflict.
- **Commit hygiene.** All 145 commits carry both trailers (`%(trailers)` parses them even under the `# Conflicts` lines); the 78 fix and feat subjects follow `type(scope): …` with the project's scopes (`telegram` is the reader, `bot` the bot); every fix but e97d7ee names its findings. Six fix commits carry no doc: three are comments or tests only (1e665d4, 7bd5909, 8c48135), one the lock file (6483f37), one a deploy.sh exclusion (9029e66), and e93db9d left three lines saying `replay.db` — already BACKLOG's last section, not repeated here.
- **Self-check** green at d43b8c6 (run here, in-memory database and fake token).

## Questions for the owner

- Is `github.com/nightloom-dev/tg-parser` public? If so, R17-003 is P1 and the folder must leave the branch's history before the merge, not only its tree.
- Merge as one `--no-ff` merge commit (recommended, R17-005) or as one squashed commit? A squash loses the per-finding commit bodies from main's log; they stay on the branch only.

## Noticed outside my scope

- `core/llm.py:506`: the reserve alert says «… мин</b> — работаю на резерве» with a long dash, to the admins (pre-existing, not the branch's) — R16.
- `/forget` of a person who owns an expired Team group erases that group's chat data, other members' «Беру» counts included (`_erase_chat` of the group's chat) — R12/R13, a decision to confirm.
- `_admin_only` answers an admin in a group differently from anyone else («Команды админов работают только в личке со мной»), which tells the group who the bot's admin is — R13.
- A banned person `/forget` keeps a bare row; a late payment on their invoice (closed `expired` by `forget`) then settles onto that row and extends a plan nobody can use, with the admins told it was paid — R14.
