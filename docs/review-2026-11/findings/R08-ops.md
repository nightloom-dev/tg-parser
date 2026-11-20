# R08 — Operations, deploy, reliability, observability, configuration

Scope covered: `scripts/deploy.sh`, `deploy/tgparser.service.in`,
`.github/workflows/deploy.yml` and `test.yml`, `src/tgparser/__main__.py`,
`core/config.py`, `.env.example`, `core/logs.py`, `core/notify.py`,
`core/registry.py` (supervisor, beat, switch), `docs/operations.md` (all),
README.md (setup/run section), `test_pipeline.py`; the parts of other modules
an ops failure runs through: `delivery/outbox.py` (`Sender._one`),
`delivery/telegram.py` (`validate`, `alert`, `_send_row`, `outbox_loop`,
`recap_loop`, `_sleep_until_recap`), `core/store.py` (`connect`, `prune_loop`,
outbox functions), `core/pipeline.run`, `delivery/billing.loop`, aiogram 3.30's
polling loop and httpx2's request logging in `.venv`. Every setting read
anywhere in `src/` and `scripts/` was listed and checked against
`.env.example`.

Not covered: DB growth over months and `VACUUM` (R03/R11); memory growth
(R11); the VPS itself (disk size, journald config, distro, whether the deploy
user is root) — not in the repo.

Repros live in
`/tmp/claude-0/-home-user-tg-parser/07046903-e027-55b9-ab42-9bbcb2d5205c/scratchpad/r08/`
(`diskfull_outbox.py`, `two_instances.py`); each is run as
`cd /home/user/tg-parser && PYTHONPATH=. uv run python <script> <dir>`.

## Findings

### R08-001 [P1] A full disk (or a read-only remount, or a long-held DB lock) makes the outbox send the same card to every queued reader once a second, for as long as it lasts
- **Where:** `src/tgparser/delivery/outbox.py:216-262` (`Sender._one`), with `telegram._send_row` → `store.record_delivery` (`telegram.py:1897`) and `store.outbox_retry` (`store.py:2200`)
- **Category:** reliability
- **What:** A card is sent first and written down after (`record_delivery` deletes the outbox row in the same transaction). When the write fails, `_one`'s `except Exception` calls `store.outbox_retry` — another write, which fails the same way and escapes the task ("Task exception was never retrieved"). The row is still due, unchanged (`tries` not incremented, `not_before` not moved), so the sender picks it again after `PER_CHAT` (1 s) and Telegram gets it again. Nothing stops it, nothing alerts, and the row never reaches `_lose`.
- **Scenario:** The VPS disk fills (journal rows with full post text, uv cache, journald, a `dump-*` left in the checkout) or ext4 remounts read-only after an I/O error — nothing on the box watches either (R08-004). Every reader with a card queued gets that card every second, at up to `SEND_RATE` (25) messages a second in total, until Telegram throttles the bot and users block it. Freed disk: each is then sent once more, since the store still says nothing was sent. A transient form of the same: another process holding SQLite's write lock for more than the default 5 s (`sqlite3.connect` without a timeout) duplicates the cards in the air.
- **Evidence:** `diskfull_outbox.py` puts a real database on a 16 MB tmpfs, queues one card for 3 readers, fills the disk with a filler file and runs the real `Sender` + `_send_row` on a fake clock for 60 s:
  ```
  queued: {'sent': 0, 'queued': 3, 'lost': 0}
  disk now full: No space left on device
  60 s (fake clock) with a full disk: 181 sends of ONE card -> {810001: 61, 810002: 60, 810003: 60}
  after the disk is freed, store says: {'sent': 0, 'queued': 3, 'lost': 0}
  ```
  and 362 × `sqlite3.OperationalError: database or disk is full`, all from un-retrieved tasks. The only alert that might arrive meanwhile is indirect: `pipeline.sink` raises out of `store.admit`, a polling source that gets it crashes, and the supervisor reports it after two crashes — while the outbox goes on.
- **Fix:** Make the outbox stop when it cannot write: (a) keep, per process, the ids of rows sent but not recorded and never pick them again (cheap, closes the loop); (b) when the post-send write or `outbox_retry` raises, hold the whole sender (`self.hold = now + 60`), log once and alert (alerts go out through `_send`, which needs no write); (c) optionally a pre-send write (`outbox SET sending = now`) so a database that takes no writes sends nothing at all. Add a check in `tests/test_outbox.py` with `PRAGMA query_only=1` as the fault. Effort: S–M.
- **Confidence:** reproduced
- Note: impact is P0-class ("sent many times to many people"); rated P1 only because the trigger is an environmental fault. The orchestrator may want to raise it, since nothing on the box would catch the fault before users do.

### R08-002 [P1] The database — users, paid plans, payments, Team groups — is backed up nowhere, and there is no restore procedure
- **Where:** `deploy/`, `scripts/deploy.sh`, `docs/operations.md` (no backup section); `core/store.py:495` (`connect`, `DB_PATH=tgparser.db` inside the git checkout)
- **Category:** ops
- **What:** Nothing in the repo or the docs copies `tgparser.db` anywhere. The only mention of a backup is the one-off advice before a migration ("take a copy of the database first") and `dump_all.py`'s note to use `.backup`. Migrations run on every start (`store.connect`: `ALTER TABLE`, `_carry_over_subscribers`, `_settings_to_profiles`) with no copy taken by `deploy.sh`.
- **Scenario:** The VPS disk dies, the provider loses the instance, a migration in a new commit goes wrong, or someone runs `git clean -fdx` in the checkout (the DB lives there, ignored but not protected). Every user's plan and `paid_until`, the payment history, Team groups and settings are gone; users who paid have nothing to show for it, and the only record is Heleket's cabinet, to be re-entered by hand. The `.env` (bot token, `TG_SESSION`, Heleket and mail keys) is on the same disk: `TG_SESSION` can only be re-minted with the reader account's phone.
- **Evidence:** `grep -rni "backup\|restore\|snapshot"` over the repo finds only `scripts/dump_all.py:31` (advice for a manual copy).
- **Fix:** A nightly (or hourly) `sqlite3 "$DB" ".backup '$BK/tgparser-$(date +%F-%H).db'"` from a systemd timer rendered by `deploy.sh` like the unit, kept N days, plus an off-box copy (restic/rclone/S3, or provider snapshots); a `.backup` before `systemctl restart` in `deploy.sh` (it is the migration point); a written restore procedure in `operations.md` (stop, copy back, remove `-wal`/`-shm`, start) tried once. Keep `.env` in a password manager. Move `DB_PATH` out of the checkout (`StateDirectory=tgparser`, `/var/lib/tgparser/tgparser.db`). Effort: S–M.
- **Confidence:** high

### R08-003 [P1] The deploy's 3-second liveness check passes a process that dies at 4–6 s: a bad `.env` deploys green into an endless crash loop
- **Where:** `scripts/deploy.sh:57-64` (`sleep 3` + `systemctl is-active`), `deploy/tgparser.service.in` (`Type=simple` by default, `Restart=always`, `RestartSec=10`)
- **Category:** ops
- **What:** With `Type=simple` the unit is `active` from the fork. Importing the entry point takes ~4 s (aiogram's pydantic types alone are 4.6 s under `-X importtime`), and `config.validate()` / `delivery.validate()` / `source.validate()` run only after that, in `main()`. So every check the comment in `deploy.sh` exists for ("A bad .env or a missing key kills the process seconds after start") fires after the check has already looked.
- **Scenario:** `ADMIN_IDS` emptied, a `MODEL_*` chain naming a provider with no key, `RECAP_HOUR=24`, a revoked `BOT_TOKEN` (fails at `bot.me()`, later still): the deploy prints `tgparser up on <sha>`, the Actions run is green, and systemd restarts the process every ~14 s forever. Nobody is told — the bot that would alert is the one that is down (R08-004).
- **Evidence:** a bad `.env` run the way the unit runs it, measured on this 4-core sandbox:
  ```
  $ env -i ... ADMIN_IDS= ... uv run --frozen python -m src.tgparser
  ADMIN_IDS is empty: nobody could manage the bot
  exited after 4.277790120 s   (then 6.205507937 s, 4.366500566 s)
  ```
  A 1-vCPU VPS is slower still.
- **Fix:** Wait longer than one restart cycle and look at the restart counter, not the state: record `systemctl show -p NRestarts --value` before, sleep ~20 s (> import + validate + `RestartSec`), and fail if `NRestarts` grew or the unit is not active; better, `Type=notify` with an `sd_notify("READY=1")` (stdlib socket, ~10 lines) once polling has started and the sources are up, so `systemctl restart` itself blocks until ready or fails. Effort: S.
- **Confidence:** reproduced

### R08-004 [P1] Nothing outside the bot watches the bot: a hung loop, a crash loop, a revoked token or a Telegram outage is learned of only when someone notices the silence
- **Where:** `core/notify.py` / `delivery/telegram.alert` (the only alert channel), `__main__.until_stopped`, `deploy/tgparser.service.in` (no `WatchdogSec`, no `OnFailure=`), `core/registry.py` (`beat` feeds `/status` only), `core/pipeline.run` (an iteration that fails forever only logs)
- **Category:** ops
- **What:** Every alert and the daily recap go out through the same bot token and process they report on. The supervisor alerts on a source that crashes, but not on one that stops beating without crashing; `pipeline.run` and the outbox log a failing iteration every 2–5 s with no alert; aiogram's `getUpdates` loop swallows every error — network, `TelegramConflictError` from a second poller, a revoked token after start — with a log line and a backoff. There is no external heartbeat, no systemd watchdog, no `OnFailure=` hook, and no disk or memory check. The only signal of death is the absence of the 10:00 recap, which a restart inside that hour also suppresses (R08-012).
- **Scenario:** The process is up but the event loop is wedged (a sync call that never returns, a deadlocked await) — systemd says `active`. Or the VPS is down, or the token was revoked, or `api.telegram.org` is unreachable from the VPS. Paying users get no cards for hours; the owner learns of it from a user, if one writes (through the same bot).
- **Fix:** (1) A dead-man's switch off the box: a loop that pings an external heartbeat (healthchecks.io / Cronitor / UptimeRobot heartbeat; the ping fails to arrive when the process, the loop or the network is dead) every few minutes, and only while the outbox and pipeline made progress or had nothing to do — plus the provider's disk alert. (2) `Type=notify` + `WatchdogSec=120` with `WATCHDOG=1` sent from the event loop, so a wedged loop is killed and restarted. (3) `OnFailure=` → a one-shot unit that `curl`s the Bot API with a **second** bot token (or mail) when the unit enters `failed` or restarts N times. (4) Turn aiogram's repeated "Failed to fetch updates – TelegramConflictError" into an alert. Effort: M.
- **Confidence:** high

### R08-005 [P2] A failed deploy leaves the checkout and the venv on the commit the self-check rejected; the next restart of any kind runs it, and there is no rollback
- **Where:** `scripts/deploy.sh:36-43` (`git pull --ff-only`, `uv sync --frozen`, then the self-check), `deploy/tgparser.service.in` (`Restart=always`)
- **Category:** ops
- **What:** "Never restart into a broken build" holds only for the restart in `deploy.sh`. By the time the self-check fails, `git pull` has moved the working tree and `uv sync` has replaced packages under the running process. The live process keeps the old code in memory, but systemd's `Restart=always`, an OOM kill or a VPS reboot (provider maintenance) starts whatever is on disk — the rejected commit, with the new venv. There is no `ORIG_HEAD` reset, no previous release directory, no `deploy.sh --rollback`, and no doc on how to roll back.
- **Scenario:** A commit pushed straight to `main` with a red self-check (CI's `test.yml` does not gate `deploy.yml`; both start on the same push). The deploy is red, the bot looks fine; two days later the VPS reboots and the bot comes up on the broken code — or crash-loops on it, unnoticed (R08-003/004). Also the reverse: a library a running process imports lazily (openai's resources are imported on first use) is loaded from the new venv into the old process.
- **Fix:** Build in a fresh directory and switch a symlink only after the check passes (`releases/<sha>`, `current -> releases/<sha>`, `WorkingDirectory=…/current`, DB outside it — see R08-002), which gives `ln -sfn releases/<prev> current && systemctl restart` as the rollback. Minimal version: on any failure after the pull, `git reset --hard ORIG_HEAD && uv sync --frozen` before exiting non-zero. Make `deploy.yml` depend on `test.yml` (`workflow_run` or one workflow with `needs:`). Effort: S (minimal) / M (releases).
- **Confidence:** high

### R08-006 [P2] Nothing stops a second instance on the same database, bot token and Telegram session — and the docs point at two ways to start one
- **Where:** `src/tgparser/__main__.py` (no lock), `scripts/deploy.sh:13-15` (`SERVICE=` renders the same `WORKDIR`, the same `.env`, the same `DB_PATH`), `docs/operations.md` ("Set `SERVICE=` to deploy a second instance under another unit name"), README "Setup" (`set -a && . ./.env && set +a && uv run python -m src.tgparser`)
- **Category:** reliability
- **What:** Within one process `registry.load` refuses a source listed twice to avoid `AUTH_KEY_DUPLICATED`, but nothing prevents two processes: no `flock` on the database, no check at start. `SERVICE=tgparser2 ./scripts/deploy.sh` from the same checkout installs a second unit on the same `.env` and database; the README's run line, typed on the box to debug, does the same next to the service; a laptop with a copy of the prod `.env` shares the token and the session.
- **Scenario:** Two outboxes read one queue and both send every card (each checks `delivered` before sending, but both check before either records); two pollers on one token get `TelegramConflictError` and split the updates between them; two Telethon clients on one `StringSession` get `AUTH_KEY_DUPLICATED`, and Telegram revokes the session — the product's main source is down until someone logs the reader account in again with its phone.
- **Evidence:** `two_instances.py` runs two real `outbox.Sender`s with the bot's `_send_row` on one file database, Telegram faked with a 250 ms request:
  ```
  20 readers, 40 messages sent; copies per reader: Counter({2: 20})
  store says: {'sent': 20, 'queued': 0, 'lost': 0}
  ```
- **Fix:** At the top of `main()`, `fcntl.flock(open(DB_PATH + ".lock", "w"), LOCK_EX | LOCK_NB)` and exit with a clear message if held (stdlib, ~6 lines; covers same-host instances, which is every case above but the laptop). Drop or rewrite the `SERVICE=` sentence (a second instance needs its own checkout, `.env`, bot token, session and database). Say in the README that a local run needs its own bot token and session, never prod's. Effort: S.
- **Confidence:** reproduced (duplicates); high (no guard)
- Note: impact would be P0 (cards to every user twice, the reader session revoked); P2 because it takes an operator's step — one the docs describe.

### R08-007 [P2] The service runs as root, unhardened, with the deploy user's `$HOME`
- **Where:** `deploy/tgparser.service.in` (no `User=`/`Group=`, `Environment=HOME=@HOME@`, no sandboxing directives)
- **Category:** security / ops
- **What:** A system unit with no `User=` runs as root. The bot parses untrusted input from Telegram chats, mail, RSS/JSON feeds and LLM answers; any code-execution bug in it or a dependency is root on the VPS, with every secret in `.env`. Side effects of root + a non-root deployer (the docs allow both): files root creates — the database and its `-wal`/`-shm` (mode 0644, world-readable), `__pycache__` directories in `.venv` for modules the self-check never imported, uv cache entries in the deployer's `~/.cache/uv` — are not the deployer's. A later `uv sync --frozen` that upgrades such a package cannot delete the root-owned `__pycache__`, and the deploy fails; `sqlite3 tgparser.db` as the deployer cannot open the WAL database for writing.
- **Fix:** Render `User=`/`Group=` from the deploying user (`@USER@` ← `id -un`), and add the cheap hardening: `NoNewPrivileges=yes`, `ProtectSystem=strict`, `ReadWritePaths=@WORKDIR@ @HOME@/.cache/uv` (or a `StateDirectory` for the DB), `PrivateTmp=yes`, `PrivateDevices=yes`, `ProtectKernelTunables=yes`, `ProtectControlGroups=yes`, `RestrictSUIDSGID=yes`, `LockPersonality=yes`, `UMask=0077`, `MemoryMax=` sized to the box. `chmod 600 .env` in `deploy.sh`. For an existing root-run box: `chown -R` the checkout, the DB and the cache once. Effort: S.
- **Confidence:** high (root, no hardening); plausible (the deploy breaking on root-owned `__pycache__`)

### R08-008 [P2] `uv run` without `--frozen` in the unit, the deploy and CI: a lock that disagrees with `pyproject.toml` is re-resolved at start — as root, from PyPI — and the self-check tests the re-resolved set, not the lock
- **Where:** `deploy/tgparser.service.in` (`ExecStart=@UV@ run python -m src.tgparser`), `scripts/deploy.sh:43` (`uv run python test_pipeline.py`), `.github/workflows/test.yml` (`uv run python test_pipeline.py`)
- **Category:** ops
- **What:** `uv sync --frozen` installs from the lock without checking it, but plain `uv run` checks the lock against `pyproject.toml` and re-locks and re-syncs when they differ. So a commit that edits a dependency in `pyproject.toml` without `uv lock`: CI and the VPS self-check silently resolve a new set (newest versions that day) and the VPS's run rewrites `uv.lock` in the checkout, so the next `git pull --ff-only` refuses once upstream touches `uv.lock`; the service's `uv run` checks again at every start, as root, and when the lock is stale and PyPI unreachable at that moment, the start fails and loops.
- **Evidence:** in a scratch copy of `pyproject.toml` + `uv.lock` with one constraint loosened (`openai>=3.3.1` → `>=3.3.0`), `uv run --offline python -c 'print("ran")'` does not run the command; it re-resolves and fails: `Because aiogram was not found in the cache ... your project's requirements are unsatisfiable. hint: Packages were unavailable because the network was disabled.` The current lock is consistent (`uv lock --check` passes).
- **Fix:** `ExecStart=@UV@ run --frozen --no-sync python -m src.tgparser` (or `@WORKDIR@/.venv/bin/python -m src.tgparser`, which also drops uv from the signal path); `uv sync --locked` in `deploy.sh` and in CI so a stale lock fails loudly; `uv run --frozen` for the self-check. Effort: S.
- **Confidence:** reproduced (uv's behaviour); high (where it applies)

### R08-009 [P2] `/logs` is drowned by a line per Telegram update and a line per LLM request
- **Where:** `core/logs.py:111-115` (`setup`: root logger at INFO, ring of 300 lines), aiogram `dispatcher.py:178` (`loggers.event.info("Update id=%s is handled…")`), httpx2 `_client.py:1085` (`logger.info('HTTP Request: …')`)
- **Category:** ops
- **What:** `logs.py` documents the house rule "one summary line per cycle … A hot loop logged per message is a log nobody reads, and 300 lines of it is the whole buffer", but two libraries break it at INFO through the root logger: aiogram logs every update (every message, every button tap of every user) and httpx2 (openai's client) every request to a model. With a few hundred users the 300-line ring `/logs` reads covers seconds, and the source and pipeline lines the operator asks for are gone; journald grows with them.
- **Fix:** In `logs.setup`, `logging.getLogger("aiogram.event").setLevel(logging.WARNING)` and the same for `httpx2`/`httpx` (and `telethon` if noisy); keep `aiogram.dispatcher` at INFO for polling start/stop and fetch errors. Effort: S.
- **Confidence:** high

### R08-010 [P2] A start that crashes loops every ~14 s for ever, and each loop reconnects the reader account and the mailbox
- **Where:** `deploy/tgparser.service.in` (`Restart=always`, `RestartSec=10`, no `StartLimitIntervalSec`/`StartLimitBurst`), `__main__.until_stopped`
- **Category:** reliability
- **What:** systemd's default start limit (5 starts in 10 s) can never trip with `RestartSec=10`, so a process that fails at start restarts ~6 000 times a day. Config errors die before the sources start, but a failure after `until_stopped` has created the tasks (`bot.me()` refused for a revoked token, a network failure at boot, an exception escaping a loop) does so with the Telegram reader and the IMAP login already under way: thousands of MTProto connects and Gmail logins a day, which is how an account gets flood-limited or a mailbox locked for "suspicious sign-ins".
- **Fix:** `StartLimitIntervalSec=600`, `StartLimitBurst=10` in `[Unit]` and an exponential back-off on restarts (`RestartSteps=`/`RestartMaxDelaySec=` on systemd ≥ 254), with `OnFailure=` reporting the `failed` state (R08-004); in `main()`, `await bot.me()` before starting the sources so a dead token stops the process before anything logs in. Effort: S.
- **Confidence:** high (the loop); plausible (the account/mailbox consequences)

### R08-011 [P3] `DRY_RUN=False`, `off` or `no` turns shadow mode on
- **Where:** `core/config.py:236`
- **Category:** ops
- **What:** `os.environ.get("DRY_RUN", "") not in ("", "0", "false")` is case-sensitive and knows one spelling of "off". `.env.example` says so, but `DRY_RUN=False` is what a Python person writes. In production that is a bot that reads, judges and stores everything and sends nobody anything, with only `/status` saying so.
- **Fix:** `.strip().lower() in ("1", "true", "yes", "on")` for on, refuse anything else unknown at `validate()`; log a WARNING at start when it is on. Effort: S.
- **Confidence:** high

### R08-012 [P3] A (re)start inside the recap hour skips that day's recap
- **Where:** `delivery/telegram.py:2098-2104` (`_sleep_until_recap`)
- **Category:** ops
- **What:** On start, a target at or before `now` is moved to tomorrow, so a deploy at 10:00:30 (or a crash loop over 10:00) sends no recap that day, although `store.claim_recap` already guarantees once-only. The recap is the owner's only daily sign of life (R08-004), and its absence after a deploy reads as "the bot is down".
- **Fix:** On start, if the recap hour of today has passed and `claim_recap(yesterday)` has not been claimed, send it now. Effort: S.
- **Confidence:** high

### R08-013 [P3] The VPS's Python is not pinned; CI's is
- **Where:** `.github/workflows/test.yml` (`UV_PYTHON: "3.13"`), `pyproject.toml` (`requires-python = ">=3.13"`), no `.python-version`
- **Category:** ops
- **What:** CI tests 3.13. On the VPS `uv sync` keeps whatever interpreter the `.venv` was created with, and a fresh box or a recreated venv gets the newest CPython uv finds or downloads (3.14+). The VPS self-check is the first place a version difference shows — after the commit is on `main`.
- **Fix:** Commit `.python-version` (`3.13`), which uv honours in CI and on the VPS alike; drop `UV_PYTHON` from the workflow. Effort: S.
- **Confidence:** high

### R08-014 [P3] Smaller deploy-path gaps
- **Where:** `scripts/deploy.sh`, `.github/workflows/deploy.yml`, `deploy/tgparser.service.in`
- **Category:** ops
- **What:**
  - `git pull --ff-only` deploys whatever branch the VPS checkout tracks; nothing checks it is `main`.
  - No lock between a manual `./scripts/deploy.sh` and the Actions one (`concurrency:` only serialises Actions runs): two `git pull`/`uv sync` at once.
  - The Actions ssh session has no keep-alive; a dropped connection SIGHUPs `deploy.sh` mid-`uv sync` or between `install` and `daemon-reload`.
  - `After=network-online.target` without `Wants=network-online.target` orders after a target nothing pulls in; at boot the first `bot.me()` may race the network (one crash, then the 10 s restart).
  - `DB_PATH` defaults to a file inside the git checkout (`git clean -fdx` deletes it; see R08-002).
- **Fix:** `git fetch origin main && git merge --ff-only origin/main` (or check `git rev-parse --abbrev-ref HEAD`); `exec 9>/tmp/tgparser-deploy.lock; flock -n 9`; run the deploy under `systemd-run --wait --collect` or `setsid` so a dropped ssh does not kill it; add `Wants=network-online.target`. Effort: S.
- **Confidence:** high

### R08-015 [P3] Times in `/logs`, `/mail` and Reddit's "added" are the VPS's local time, everything else is `RECAP_TZ`
- **Where:** `core/logs.py:71`, `sources/mail/adapter.py:977`, `sources/reddit/adapter.py:363` (`time.localtime`)
- **Category:** ux (admin)
- **What:** A VPS on UTC shows `/logs` three hours behind `/status`, `/stats` and the cards (Moscow), with no zone written. Small, but it is the timeline an operator lines up during an incident.
- **Fix:** `datetime.fromtimestamp(at, config.tz())`. Effort: S.
- **Confidence:** high

### R08-016 [P3] The self-check reads the shell's environment: from a shell that sourced the prod `.env`, it fails good commits and sends a real, signed invoice request to Heleket
- **Where:** `test_pipeline.py:17-24` (pops only `MODEL_*`, `*_BASE_URL`, `*_API_KEY`, `*_TIMEOUT`); README "Setup" (`set -a && . ./.env && set +a && uv run python -m src.tgparser`); `scripts/deploy.sh:43`
- **Category:** tests / ops
- **What:** The runner clears the provider keys but leaves every other setting the shell carries. `HELEKET_MERCHANT`/`HELEKET_KEY` turn billing live (`billing.live()`), and the UX walk then opens an invoice against `api.heleket.com` with them; `DRY_RUN`, `SOURCES` change what the checks see. A deploy by hand from a shell that ran the README's line is red on a good commit — and has made a real invoice in the production merchant account first.
- **Evidence:** each run in a network namespace with no network (`unshare -n`), plain environment otherwise: the full self-check passes offline in 35 s; with `HELEKET_MERCHANT=m HELEKET_KEY=k` it logs `invoice #1 for 880001 not made: Cannot connect to host api.heleket.com:443 … [Temporary failure in name resolution]` (user 880001 is `tests/test_ux.py`'s ANNA) and fails `test_ux`'s `assert len(still) >= 5`; with `DRY_RUN=1` it fails `assert admin.sent[-1] == texts.BROADCAST_NOBODY`; with `SOURCES="telegram reddit hn boards mail"` a stats check fails on the order of its headings. `MAIL_*`, `WEB3CAREER_TOKEN`, `SEND_RATE`, `SUPPORT_CONTACT`, `JOURNAL_DAYS` pass and reach nothing.
- **Fix:** In `test_pipeline.py`, drop every variable `.env.example` names (parse it) or start from a clean environment (`HELEKET_*`, `DRY_RUN`, `SOURCES`, `MAIL_*`, `*_TOKEN` at least) before setting the fakes. Effort: S.
- **Confidence:** reproduced

### R08-017 [P3] `.env` means one thing to systemd and another to the `set -a && . ./.env` every doc tells operators to run
- **Where:** `.env.example:66` (`REDDIT_USER_AGENT=tg-parser/0.1 (+https://…)`), `:75` (`HN_THREADS=hiring freelancer`), `:92` (`BOARDS=remoteok hashtagweb3 …`), the commented multi-word `MODEL_*` chains; README:99, `docs/mail.md:105,251`, `docs/hn.md:94`, `docs/boards.md:153`, the docstrings of `scripts/llmprobe.py`, `mailprobe.py`, `dump_all.py`
- **Category:** ops / docs
- **What:** systemd's `EnvironmentFile` keeps an unquoted value's inner spaces and takes `(` literally; bash does neither. Sourced, a `.env` copied from the example stops at line 66 with a syntax error; with that line gone or edited, `HN_THREADS=hiring freelancer` sets nothing and tries to run a command `freelancer`, and a `MODEL_CHEAP=nim:… openrouter:… openrouter:…` chain is dropped the same way, so the command falls back to the default `gpt-4o-mini` on `LLM_BASE_URL`. `llmprobe.py` then probes chains the bot does not run, `replay.py`/`dump_all.py` read other sources than production, and the README's way to run the bot by hand runs a different configuration from the service.
- **Evidence:** `env -i PATH=$PATH bash -c 'set -a && . ./env.sample && …'` on a copy of `.env.example`: `./env.sample: line 66: syntax error near unexpected token '('`.
- **Fix:** Quote every value with a space or a parenthesis in `.env.example` and say so at its top (`"…"` reads the same to systemd, bash and `uv run --env-file`; checked for bash and uv). Note that `uv run --env-file .env` is no escape on its own: it rejects the unquoted line with a warning and loads **nothing** from the file. Effort: S.
- **Confidence:** reproduced (bash); high (systemd's reading)

### R08-018 [P3] CI actions are pinned to tags; the workflows declare no token permissions
- **Where:** `.github/workflows/test.yml` (`actions/checkout@v4`, `astral-sh/setup-uv@v6`), both workflows (no `permissions:`)
- **Category:** security (supply chain)
- **What:** A moved tag runs new code in CI. CI holds no secrets and `deploy.yml` uses no third-party action, so the blast radius is the repo token's default permissions.
- **Fix:** Pin to commit SHAs (with the tag in a comment, Dependabot keeps them fresh); `permissions: contents: read` at the top of both. Effort: S.
- **Confidence:** high

## Checked and found sound

- **Settings ↔ `.env.example`:** every variable read in `src/` (core, delivery, each source; `<NAME>_BASE_URL/_API_KEY/_TIMEOUT` providers; `WEB3CAREER_TOKEN` via `boards.py`) appears in `.env.example` with a comment. Scripts' own (`TG_DUMP_SESSION`, `REPLAY_DB`, `EVAL_DB`, `SERVICE`) are documented in their docstrings.
- **Fail-fast validation:** `config.validate` (chains, empty `SOURCES`, `RECAP_HOUR`, `JOURNAL_DAYS`, `RECAP_TZ`, removed settings warned not fatal), `telegram.validate` (`BOT_TOKEN`, non-empty `ADMIN_IDS`, `SEND_RATE` 1–30), `registry.load` (unknown/duplicate source, a malformed value at an adapter's import turned into a named `SystemExit`). A malformed number in core settings raises a `ValueError` traceback at import, which still stops the start (only the message is worse). The defaults are safe for production: `DRY_RUN` off, `ADMIN_IDS` required, `DB_PATH` relative to the `WorkingDirectory` the unit renders.
- **Graceful stop:** `until_stopped` cancels every job once (a second SIGTERM from uv's forwarding is ignored), the outbox lands what is in the air for `STOP_GRACE` 10 s, and `TimeoutStopSec=30` covers it; `KillMode=control-group` and `systemctl restart`'s stop-then-start mean a restart never overlaps the old process. Covered by `test_sigterm_stops_the_bot_once_the_cards_in_the_air_landed`.
- **The process survives its parts:** `supervise` never raises and backs off 5 s → 300 s with a crash alert after two; `pipeline.run`, `outbox_loop`, `billing.loop`, `recap_loop`, `prune_loop` all catch and continue; only `start_polling` (`bot.me()` at start) and startup can end the process.
- **Self-check on the VPS** does not touch production when run by the Actions deploy: `test_pipeline.py` forces `DB_PATH=:memory:`, a fake token and empty provider keys before any import; `deploy.sh` does not source `.env`; the checks that need a file use `tempfile` directories; the whole run passes with no network at all (`unshare -n`, 35 s), so a VPS with a flaky uplink does not fail deploys. (A shell that sourced `.env` is the exception: R08-016.)
- **Secrets in logs:** `logs.py` keeps tokens and letters out by rule; the web3.career token is scrubbed from every exception and redirect (`boards/feeds.scrub`); `/status` names secrets without values; log lines about users carry ids, not names. (One caveat for R02: httpx2 logs every model request's full URL at INFO — harmless unless a provider's `BASE_URL` carries a key in its query, which `Provider.shown_url` anticipates for `/status` but the library log does not.)
- **Deploy workflow:** the runner's key is pinned by `command=…,restrict` to `deploy.sh`, `VPS_KNOWN_HOSTS` pins the host key, no third-party action touches secrets, `concurrency: deploy` without cancel-in-progress never cuts a deploy halfway.
- **Time zones:** day buckets, the recap clock and cards use `config.tz()` (`RECAP_TZ`, default Europe/Moscow, no DST); the VPS's own zone matters only for the three displays in R08-015.

## Questions for the owner

- Is the VPS deploy user root or a sudoer? (Decides how R08-007's ownership fix is applied.)
- Where should backups go off the box (S3-compatible bucket, the provider's snapshots, another server), and how much loss is acceptable — a day, an hour?
- Which external heartbeat service is acceptable (healthchecks.io is free for this), and should the "bot is down" alert go to a second bot, e-mail, or both?
- How large is the VPS disk, and is journald persistent with a size cap there?

## Noticed outside my scope

- R03/R04: the same "send, then write down" ordering in `Sender._one` duplicates cards whenever the write after a successful send raises for any reason, not only a full disk (R08-001's fix covers it).
- R03: `sqlite3.connect` uses the default 5 s busy timeout on the event-loop thread: an external writer holding the lock blocks the whole bot for up to 5 s per statement, then fails the write.
- R03: `PRAGMA synchronous=NORMAL` in WAL mode can roll back the last commits on power loss or a kernel crash — a payment settled just before is then un-settled on disk (R01 to confirm billing re-reads the invoice and settles again).
- R02: the service runs as root (R08-007) — relevant to the impact of any parsing or dependency bug R02 finds.
