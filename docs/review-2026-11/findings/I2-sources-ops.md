# I2 — integration review: sources and operations

Scope covered: `git diff f15ce2c..HEAD` (HEAD = 8f71055, W2-4 included) and
the changed functions read whole, in context, for `scripts/deploy.sh`,
`deploy/*.in`, `.github/workflows/`, `scripts/backup.py`,
`src/tgparser/delivery/heartbeat.py`, `src/tgparser/__main__.py`,
`test_pipeline.py`, `tests/test_ops.py`, `scripts/replay.py`,
`scripts/mailprobe.py`, `scripts/dump_all.py` (mail and session guard),
`scripts/screens.py`; `sources/telegram/` (adapter, store), `sources/mail/`
(`auth.py`, `adapter.py`, `linkedin.py`), `sources/reddit|hn|boards`
(`notify.Owed` and their run loops), `core/notify.Owed`, `core/registry`
(health, supervise) as the heartbeat reads it, the outbox's `Sender` as the
heartbeat reads it; `.env.example` ↔ `core/config.py` ↔ docs; docs/sources.md,
docs/mail.md, docs/operations.md (Deployment, Watched from outside, Backups),
REPORT.md's owner checklist.

Repros are in
`/tmp/claude-0/-home-user-tg-parser/07046903-e027-55b9-ab42-9bbcb2d5205c/scratchpad/i2/`:
`sim/setup.sh` + `sim/mkx.sh` (a scratch origin and "VPS" checkout cloned
from this repo, stubbed `sudo`/`systemctl`/`uv`/`journalctl`/`sleep` on
`$HOME/.local/bin`), `two_bots.py`, `ar.py`, `mk.py`.

Not covered: a real systemd (no PID 1 here: `RestartSteps`, `NRestarts` reset
and `EnvironmentFile` quoting are from the docs, not run); a backup run as a
user other than the database's (the sandbox's scratch dirs are root-only);
real Gmail letters (no mailbox: the Authentication-Results shapes in `ar.py`
are from memory of Gmail's format).

No P0 or P1 found: the fixes hold together in my scope. What follows is P2/P3.

## Findings

### I2-001 [P2] Two bots on one box share the default backup folder and the same timer second: each keeps half its copies, and the restore can pick the other bot's database
- **Where:** `scripts/backup.py` (`settings`, `copy`, `prune`, `STAMP`), `deploy/tgparser-backup.timer.in` (`OnCalendar=*-*-* 01:17:00 UTC`), `scripts/deploy.sh` `install_backup`
- **Category:** ops
- **What:** docs/operations.md says a second bot needs "a checkout of its own with its own `.env`", installed with `SERVICE=<other>`; `install_backup` then installs `<other>-backup.timer` with the same `OnCalendar`, and both default to `~/tgparser-backups` of the deploying user. Copies are named only by the UTC second (`tgparser-<stamp>.db`), never by bot or database, and `prune` keeps the newest `BACKUP_KEEP` of whatever matches that name in the folder.
- **Scenario:** a staging or second bot deployed beside production by the same user, `BACKUP_DIR` left empty in both `.env`s. Both timers fire at 01:17:00 (systemd coalesces equal calendar events): if both stamp the same second the second fails ("is there already: one copy a second") — or, racing, both write the same `.partial` — and every day after, each bot's copies push out the other's: 14 kept means 7 days of each. The restore procedure says "the newest copy is last" — `ls` shows the two interleaved, indistinguishable by name, and the newest may be the other bot's database (other users, other payments).
- **Evidence:** `two_bots.py` (backup.py's own `copy`/`prune`, two databases, one folder, `BACKUP_KEEP=4`):
  ```
  A: tgparser-20261121T011703Z.db
  B fails: .../tgparser-20261121T011703Z.db is there already: one copy a second
  tgparser-20261124T011703Z.db -> bot A
  tgparser-20261124T011704Z.db -> bot B
  tgparser-20261125T011703Z.db -> bot A
  tgparser-20261125T011704Z.db -> bot B
  ```
- **Fix:** name the copy after the database (`<DB_PATH stem>-<stamp>.db`, prune on that prefix) or default `BACKUP_DIR` to `~/<SERVICE>-backups` (render `@SERVICE@` into the backup unit as an env var); say in Backups that two bots need two folders. Effort: S.
- **Confidence:** reproduced (the shared-folder behaviour); the same-second collision depends on systemd firing both in one second, which coalesced timers usually do.

### I2-002 [P2] The unsigned-forum alert tells the admin to add "the Discourse hosting's" domain, which, if shared by every hosted forum, lets any Discourse site forge n8n/Make topics again
- **Where:** `src/tgparser/sources/mail/adapter.py:944` (`_unsigned_alert` text), the `FORUM_DKIM` comment at `:209`, docs/mail.md ("may sign as its host's mail domain instead")
- **Category:** security
- **What:** the fix makes a forum letter count only with `dkim=pass` from a domain `MAIL_FORUM_DKIM` names, because every other header (List-Id included) is the sender's. The alert that fires when topics are turned away says: «Если форум подписывает письма другим доменом (своим или хостинга Discourse), добавь его». A hosting provider's sending domain is the case docs/mail.md itself forbids ("never a mail provider's own domain … anyone with an account there gets that signature too"): if hosted Discourse signs with one shared domain, every hosted forum's mail carries it, and checking "against a real letter of the forum" cannot tell a shared domain from the forum's own.
- **Scenario:** REPORT item 5 has the owner run mailprobe; it shows `dkim=pass header.i=@<discourse-mail-domain>`; the owner adds `n8n:<that domain>` as the alert suggests. Anyone who runs a Discourse site on the same hosting sends the bot's mailbox a letter with `List-Id: … jobs.community.n8n.io`, signed by that same domain: it passes, puts the sender's link and text on every matching card, and pre-claims a real topic id — exactly R02/R06's original finding.
- **Evidence:** `auth.signed_by` checks only the signer domain; `examine` has nothing that ties the letter to the forum beyond List-Id/Message-Id, which the sender writes.
- **Fix:** drop "или хостинга Discourse" from the alert and say the opposite in docs/mail.md (a signer shared by other customers is no proof); if the forum really signs only with a shared domain, require more than DKIM (e.g. Gmail's `dmarc=pass` with `header.from=` the forum's own domain, which `auth._results` can read safely since comments are dropped and quotes kept whole). Effort: S (text) / M (dmarc).
- **Confidence:** plausible — whether hosted Discourse signs n8n's/Make's mail with a shared domain is unknown here; REPORT item 5 will show it.

### I2-003 [P3] A `backups/` folder in the checkout fails the deploy gate on every deploy, with a message that reads like a bad `.env`
- **Where:** `tests/test_ops.py:466-469` (`test_a_backup_that_fails_says_so_and_keeps_the_copies_it_had`)
- **Category:** tests / ops
- **What:** the check asserts `not (ROOT / "backups").exists()` after asking backup.py to write there. The check runs on the VPS as the deploy gate, in the production checkout, so any folder of that name there fails it.
- **Scenario:** an owner who, before this feature, copied the database by hand into `~/tg-parser/backups/` (the obvious name). Every deploy now fails the self-check and rolls back; the output is `AssertionError: backup failed: BACKUP_DIR …/backups is in the checkout … put it outside`, which points at `.env`, not at the folder. Nothing ships until someone moves it.
- **Evidence:** the scratch "VPS" checkout at 8f71055 with `backups/` present: `test_pipeline.py test_a_backup_that_fails` → the AssertionError above; without it: `1 of 486 checks passed`.
- **Fix:** use a name in a temp dir that the test owns (`ROOT / f"backups-check-{uuid}"`), or assert only on the exit code and the message. Effort: S.
- **Confidence:** reproduced

### I2-004 [P3] With a non-root deploying user, the backup folder is root's alone, and the documented restore steps fail without sudo
- **Where:** `deploy/tgparser-backup.service.in` (no `User=`, `Environment=HOME=@HOME@`), `scripts/backup.py` `copy` (`mkdir(mode=0o700)` under `umask 077`), docs/operations.md Backups → Restore
- **Category:** docs / ops
- **What:** the unit runs as root with `HOME` the deploying user's, so `~/tgparser-backups` is created in that user's home as `root:root 0700`, copies `0600 root`. docs/operations.md supports deploying as a non-root user with `NOPASSWD` for systemctl/install/journalctl, and its restore says `ls ~/tgparser-backups` and `du -sh ~/tgparser-backups` without sudo, and `rclone copy offsite:… ~/tgparser-backups/` as that user.
- **Scenario:** restore day, deploying user `deploy`: `ls ~/tgparser-backups` → Permission denied; `sudo ls` is not in the NOPASSWD list either. The user cannot even delete the folder in their own home.
- **Fix:** either chown the folder and copies to the owner of the checkout (or of `DB_PATH`), or write `sudo` into each restore step and say the folder is root's. REPORT item 8 (`User=` in both units) also fixes it once done. Effort: S.
- **Confidence:** high

### I2-005 [P3] `scripts/replay.py` writes into `replay.db`, which is tracked in git: a replay on the box dirties the checkout that the deploy pulls and rolls back
- **Where:** `scripts/replay.py` (`DB_PATH = REPLAY_DB or "replay.db"`); `git ls-files` lists `replay.db` (committed in 7e2efa6)
- **Category:** ops
- **What:** not new on this branch, but the new `roll_back` (`git reset --keep`) and the pull both refuse to overwrite a modified tracked file. A replay run on the VPS (docs/operations.md says it is safe there) leaves ` M replay.db`.
- **Scenario:** any later commit that touches `replay.db` (a cleanup that deletes it, say) makes `git pull --ff-only` fail on the VPS: every deploy is red until someone resets the file by hand. Today's branch does not touch it, and `reset --keep` succeeded in the simulation with ` M replay.db` (`sim/t2`).
- **Fix:** `git rm --cached replay.db` and add `replay.db*` to `.gitignore`. Effort: S.
- **Confidence:** high

### I2-006 [P3] A basic group that became a supergroup before this deploy stays silently dead: the migration is only seen in history the cursor has not passed
- **Where:** `src/tgparser/sources/telegram/adapter.py` `_catch_up` (the `MessageActionChatMigrateTo` check), `_migrated`
- **Category:** correctness
- **What:** the fix follows a migration when a read meets the old group's last message, the migration notice. The code before this branch read that notice as an empty message and moved the cursor past it, so for any group that migrated before the deploy the notice is behind the cursor and is never read again; the old id reads successfully with nothing new for ever (no failure, so no ⛔ and no alert). docs/sources.md now says a migrated group "moves there", which reads as covering these too.
- **Scenario:** a live chat on the list that grew into a supergroup last month: its orders stopped then, and still do after the deploy.
- **Fix:** a one-off check at deploy: every `sources` row whose id is a basic group's (negative, not `-100…`) — ask `GetFullChat`/`getChats` for `migrated_to`, or have the owner re-add those through `/add`. Effort: S.
- **Confidence:** high that the notice is never read again (the old `_offer` moved the cursor past every empty message); plausible that the old id then reads empty rather than erroring — if Telegram refuses it instead, the new counters show ⛔ and alert, which is fine.

### I2-007 [P3] The Telegram reader's "chat cannot be read" alert is marked told before it is sent and never kept, unlike every other source after W2-4
- **Where:** `src/tgparser/sources/telegram/adapter.py` `_tell` (`tg_store.mark_alerted(...)` then `notify.alert(...)`, its answer ignored)
- **Category:** reliability
- **What:** sources/CLAUDE.md now says a source "keeps the alert until an admin got it: `notify.alert` says whether one did, and `notify.Owed` keeps what reached nobody". Reddit, HN, boards and the mailbox do; this `_tell` (in the source, not delivery's `_tell`) marks `alerted=1` first and drops the alert when it reached nobody (Telegram down). The `✅ снова читается` half is popped from `_back` the same way.
- **Scenario:** the Bot API is unreachable for a while when a chat crosses three failures; the alert is logged and never sent. `/status` and `/list` still show ⛔, so it is found by whoever looks.
- **Fix:** send through a `notify.Owed` and mark alerted only when told. Effort: S.
- **Confidence:** high

### I2-008 [P3] The joins-a-day ledger starts empty at the deploy, so the day around it allows twice the quota
- **Where:** `src/tgparser/sources/telegram/store.py` (`tg_joins`, `joins_today`)
- **Category:** reliability (ban risk)
- **What:** `joins_today` used to count `⚡` rows added in the last 24 h; it now counts `tg_joins`, which the migration creates empty and does not backfill from `sources.added_at`.
- **Scenario:** three joins in the morning, deploy at noon, three more joins in the afternoon: six in a day, the pattern the quota exists to avoid. Once only.
- **Fix:** on creating `tg_joins`, insert one row per live `sources` row with `added_at` in the last day. Effort: S.
- **Confidence:** high

### I2-009 [P3] A letter cut at LETTER_MAX is counted `too_big` again by every cycle that fetches it after a failed one
- **Where:** `src/tgparser/sources/mail/adapter.py` `_fetch` (`_cut.append`), `_cycle` (drained only after `_fetch_new` returns)
- **Category:** correctness (stats)
- **What:** `_cut` is filled per fetch; when a later fetch in the same batch raises, `_fetch_new` raises, the cycle fails, `_cut` is not drained, the next cycle fetches the same letter, appends it again and then counts both.
- **Fix:** clear `_cut` at the start of `_read_new`, or return the cut uids with the letters. Effort: S.
- **Confidence:** high

### I2-010 [P3] With every admin unreachable, each source's owed alert is retried at every poll, with an ERROR line (and a traceback for "chat not found") each time
- **Where:** `core/notify.Owed.tell` at the start of every `_poll`/`_cycle` (HN, boards, mail), `delivery.alert`/`_send`
- **Category:** ops
- **What:** an admin who never pressed /start in the bot (common right after setup) or blocked it gets nothing; `alert` returns False, `Owed` keeps the text and tries again at the next poll of every board, HN and the mailbox, and every try logs `an alert reached no admin: <text>`, plus `send failed` with a traceback for a chat Telegram does not know. The `/logs` ring buffer (300 lines) fills with them.
- **Fix:** none needed for launch beyond making sure each admin has started the bot; optionally back the retries off (once per N minutes) in `Owed`. Effort: S.
- **Confidence:** high

## Checked and found sound

- **First deploy after the merge runs the old deploy.sh to the end.** `git pull` replaces `scripts/deploy.sh` with a new inode (960620 → 960645 in `sim/t1`), bash keeps reading the old one, and the old flow completes: `uv sync --frozen`, plain `uv run` self-check, the new unit rendered with the same three placeholders, restart, 3 s check. No backup timer until the second deploy — REPORT item 7 already says so. `uv lock --check` is clean, so the old plain `uv run` does not rewrite `uv.lock`.
- **deploy.sh rollbacks, simulated:** a failed self-check on a commit that adds files and changes the unit (`sim/t2`) resets to BEFORE with `--keep` (an untracked file and a modified tracked file not in the range are kept), syncs, re-renders and reinstalls the unit, restarts only the running bot and watches it; a bot that does not stay up (`sim/t3`: a crash during the 20 s) rolls back and restarts onto BEFORE. `bash -n` clean; every `sudo` is `install`, `systemctl` or `journalctl`; `SERVICE=` names the bot unit and both backup units consistently (the timer activates `$SERVICE-backup.service` by name). `set -e` inside `stays_up` is off (always called in a condition), and its journal print cannot abort a rollback.
- **Single-instance lock × restart:** `systemctl restart` stops the whole cgroup (or SIGKILLs it at `TimeoutStopSec=30`) before the start, so the old process never holds the flock when the new one takes it. The stop budget holds: polling ≤5+5 s, outbox `STOP_GRACE` 10 s and Telethon's 10 s disconnect run in parallel; a mail IMAP call in a thread can outlive 30 s and be SIGKILLed, after the outbox has landed — harmless. `.lock` is covered by `.gitignore` (`tgparser.db*`), the restore moves it, `:memory:` skips it, `replay.py dump` tests it with `LOCK_SH|LOCK_NB` correctly.
- **`__main__` order:** `_only_one` before anything is opened; `sqlite3` would fail on a missing directory the same way, so no new start failure. `_polling` stops aiogram's own task and waits for handlers; the bot session is closed last in `serve`.
- **Heartbeat:** the URL never reaches a log (only exception class names; `trouble()` errors cannot contain it; `/status` does not show it); `loop()` never raises into `until_stopped`; a source switched off is ignored; DRY_RUN still beats (alerts return True, the outbox still stamps `sent_at`). The outbox test measures "time since the last send" only while a row is due, so a quiet night followed by a new card can withhold one beat only in a one-iteration race — not a real false alarm. Polling sources raise to the supervisor only on a fatal (HTTP 4xx), so a site outage does not withhold the beat, as documented.
- **Backups:** `?mode=ro` works on a live WAL database held by another process, and on a cleanly stopped one (it creates an empty `-wal` and a `-shm` with the database's own mode and, as root, owner); prune removes only `tgparser-<stamp>.db` beyond KEEP and stale `.partial`; `BACKUP_DIR` relative or inside the checkout is refused; a failing `BACKUP_COMMAND`'s words are not printed. `Type=oneshot` has no start timeout to cut a long upload (the script's own 3600 s does).
- **Mail auth parser** against realistic Gmail shapes (`ar.py`): a forwarded LinkedIn alert with `arc=pass (…dkim=pass dkdomain=…)`, quoted `smtp.mailfrom` and DMARC comment passes; uppercase header and values, two signatures, `header.d=`, a `temperror` before a `pass` all pass. An `arc=` result before the dkim results, or an unbalanced quote/paren anywhere in the top header, is not believed — only a sender's own envelope can do the latter, and Gmail writes dkim first. LinkedIn's check moved before the body; the old regex accepted strictly more, but nothing Gmail writes for these letters.
- **Mail read-only and caps:** the partial fetch is `(RFC822.SIZE BODY.PEEK[]<0.1048576>)` under EXAMINE; `RFC822.SIZE` sets no flag; the size is read whether it comes before or after the literal; `mailprobe.py` and `dump_all.py` fetch with `BODY.PEEK[]` and now verify TLS (same `create_default_context()` aiohttp already uses for Reddit/HN/boards on the box). `examine` in a thread touches no database or shared state (`linkedin.parse` is pure; `store` is opened with `check_same_thread=False` anyway). 64 KB of text is well above a LinkedIn digest.
- **Telegram reader:** an update moves no cursor and the sweep pages from the cursor until a short page, re-offering what updates handed over (`store.admit` and `journal_skip` are idempotent, `_in_context` keeps the window from doubling); a removed chat ends the paging (`_live` re-read); a migration breaks the page and moves the row with counters reset, `UPDATE OR IGNORE` + `DELETE` when the supergroup is listed already; `failing()`/`mark_alerted()` run with no await between them, so the poll and sweep `_tell`s cannot both alert; counters persist across restarts and go with `/remove`; `connect()`+`get_me()` is exactly what `start()` did for a valid session (Telethon 1.x `_start`); `AuthKeyDuplicatedError` is an `AuthKeyError`, the 401s are `UnauthorizedError`.
- **Reddit/HN/boards `Owed`:** each keeps what reached nobody and tells it at the next poll before anything new; Reddit keeps its losses in the store until told; boards unflag `told`/`alerted` when nobody got it.
- **Settings:** `MAIL_FORUM_DKIM`, `DEDUP_HASH_WINDOW` (604800 = 7×86400), `HEARTBEAT_URL`, `HEARTBEAT_EVERY` (300, ≥30 checked), `BACKUP_DIR`, `BACKUP_KEEP` (14), `BACKUP_COMMAND` have the same default in `.env.example`, code and docs. `test_pipeline.py` and `screens.py` drop the 71 names `.env.example` lists, none of them a system variable.
- **CI:** `uv sync --locked` then `uv run --frozen --no-sync`, as the VPS and the unit run it. Self-check green at 8f71055 (486 checks), tree clean after it.

## Questions for the owner

- Is a second bot (staging) on the same VPS planned? If so, give each its own `BACKUP_DIR` before the second one's first deploy (I2-001).
- What does `mailprobe.py 5 --all` show as the n8n and Make letters' `dkim=pass` domain? If it is a domain other Discourse sites also send as, adding it is not safe (I2-002).

## Noticed outside my scope

- `scripts/dump_all.py` and `scripts/replay.py` docstrings still say plain `uv run`, which docs/operations.md now tells people not to use on the box (`--frozen`) — R08.
