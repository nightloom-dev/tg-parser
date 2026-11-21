# R16 — Docs, settings and the bot's texts against what runs

Scope covered: every `os.environ` read in `src/` and `scripts/` against
`.env.example` (presence, default, comment) and `test_pipeline.py`'s drop
list; every doc changed since `f15ce2c` (`bot.md`, `billing.md`,
`operations.md`, `mail.md`, `sources.md`, `pipeline.md`, `llm.md`, `stats.md`,
`reddit.md`, `hn.md`, `boards.md`, `product/decisions.md`) for the parts the
fixes changed; every named constant a doc gives a number for (scripted:
`consts.py`); every Russian quote in the docs against the code (scripted:
`quotes.py`); every markdown link and anchor (scripted: `anchors.py`); the
restore steps of `operations.md#backups` followed against `scripts/backup.py`,
the units and `__main__._only_one`; `deploy.sh` against
`operations.md#deployment`; root and layer `CLAUDE.md` and README tables
against the files on disk and the commits that added files; the code commits
since `f15ce2c` that changed no doc; every screen of `scripts/screens.py` in
both languages (140 each), plus the new texts the walk does not reach (the
live invoice, the payer's notices, `/forget`, the admins' billing alerts)
rendered in both languages with `texts_dump.py`; the whole
`texts.py`/`texts_en.py` diff; every Russian string added outside `texts*.py`
(the admins' alerts). Scratch scripts and outputs:
`/tmp/claude-0/-home-user-tg-parser/07046903-e027-55b9-ab42-9bbcb2d5205c/scratchpad/r16/`.

Not covered: `docs/reddit.md`, `hn.md`, `boards.md` beyond their changed
lines; the English screens beyond a scan for Russian leaking in and the
changed texts read side by side; `docs/product/` beyond `decisions.md`'s diff;
`docs/stats.md` beyond its changed rows.

## Findings

### R16-001 [P2] `dump_all.py` writes `HEARTBEAT_URL` and `BACKUP_COMMAND` in clear into the dump's `manifest.json`, the archive the docs say to copy off the box
- **Where:** `scripts/dump_all.py:148` (`SECRET`), `:701` (`_config`), `:859–881` (manifest)
- **Category:** security / docs
- **What:** The manifest carries "the settings (no secret's value)": every
  name `.env.example` lists, its value unless `SECRET` matches the name
  (`KEY|PASS|SESSION|TOKEN|HASH|SECRET|…`). The two settings this branch
  added that its own docs call secret match none of it: `HEARTBEAT_URL`
  ("whoever has it can keep the check green, so it is never logged or shown",
  `operations.md`, `.env.example`) and `BACKUP_COMMAND` ("its words are never
  repeated in what the script says, since they may carry a key"). Their
  values go into `manifest.json` and `dump-<stamp>.tar.gz`, "the one file to
  copy off the box" for prompt testing.
- **Scenario:** the owner sets `HEARTBEAT_URL` and, as `operations.md`
  suggests, ends `BACKUP_COMMAND` with a second check's ping
  (`… && curl … https://hc-ping.com/<uuid>`), or an inline key
  (`AWS_SECRET_ACCESS_KEY=… aws s3 cp "$1" …`). Someone runs
  `dump_all.py --days 7` and shares the archive with whoever tunes the
  prompts. Whoever holds it can keep both checks green through a real outage,
  or use the key.
- **Evidence:** `r16/dump_secret.py` (fake values, `_config()` called as
  `main` calls it):
  ```
  HEARTBEAT_URL -> VALUE: https://hc-ping.com/FAKE-UUID-0000
  BACKUP_COMMAND -> VALUE: rclone copy "$1" offsite:x && curl -fsS https://hc-ping.com/FAKE-UUID-1111
  BOT_TOKEN -> named as secret
  ```
- **Fix:** add `URL$|COMMAND$` (or the two names) to `SECRET`; better, mark
  secrets in `.env.example` (e.g. a `# secret` comment the script reads) so a
  new one cannot be missed again. Effort: S.
- **Confidence:** reproduced

### R16-002 [P3] Three docs still say `replay.py` writes into `replay.db`; it writes `replay-scratch.db`, and `replay.db` is still tracked
- **Where:** `README.md:73`, `docs/hn.md:93`, `docs/boards.md:152`; `scripts/replay.py:57`; `git ls-files replay.db`
- **Category:** docs
- **What:** e93db9d (I2-005) renamed the scratch file to `replay-scratch.db`
  and changed no doc (it is the only code commit of the branch besides two
  comment-only ones that touched no doc). Someone looking for the replay's
  results opens `replay.db`, the stale tracked file, and reads an old run.
  Root `CLAUDE.md` also says replay and eval "force a scratch database", while
  `REPLAY_DB`/`EVAL_DB` take any path, the production one included.
- **Fix:** `replay-scratch.db` in the three places; `git rm --cached replay.db`
  (REPORT item 12 already lists it); "a scratch database, `REPLAY_DB` aside"
  in `CLAUDE.md`. Effort: S.
- **Confidence:** high

### R16-003 [P3] An admin's `/help` in a Team group shows the admins' part to the group, which `bot.md` says never happens
- **Where:** `src/tgparser/delivery/telegram.py:2687` (`cmd_help`: `help_text(is_admin(m))`); `docs/bot.md:9`, `:43–51`
- **Category:** ux / docs
- **What:** The branch made admin commands DM-only and `bot.md` explains why:
  an admin is often in a customer's Team group, and "the admin commands are
  never advertised to a group". `/help` is answered anywhere and adds «Для
  админов» and every admin command with its arguments whenever the sender is
  an admin, in the group too.
- **Scenario:** an admin helping a customer types `/help` in their group:
  the group reads `/users`, `/user id`, `/ban`, `/forget`, `/plan … team`,
  `/broadcast` and the «Блок» explanation.
- **Fix:** `help_text(is_admin(m) and m.chat.type == ChatType.PRIVATE)`; the
  table row then says "plus the admin part, in an admin's DM". Effort: S.
- **Confidence:** high

### R16-004 [P3] Long dashes in the admins' LLM alerts, against the rule the whole bot is held to
- **Where:** `src/tgparser/core/llm.py:435` (`_chain_note`), `:502`, `:506` (`_gone`: «… мин</b> — работаю на резерве, это платно.»)
- **Category:** copy / tests
- **What:** `delivery/CLAUDE.md`: "No long dash in anything the bot says, to a
  user or an admin". `test_ux` (`NEVER`) and `test_lang` read the walk and
  `texts*.py`; alerts built in `core/` and the adapters are read by nothing.
  An AST scan of every non-docstring string in `src/` finds these three, all
  in Russian admin alerts; every other `—` is in a log line, a prompt or a
  regex. Pre-existing, not caught because nothing checks there. Also: the new
  «База не принимает запись» alert (`telegram.py:2135`) says «Проверьте», the
  one «вы» among the admins' texts, which all say «проверь», «разберись».
- **Fix:** hyphens; a check that scans `notify.alert`/`_tell` arguments (or
  every Cyrillic literal in `src/`) for `—`. Effort: S.
- **Confidence:** high (scan: `r16/dashes.py`)

### R16-005 [P3] Docs quote texts the bot no longer says
- **Where:** `docs/mail.md:249–251`; `docs/bot.md:851`; `docs/stats.md:18`
- **Category:** docs
- **What:** scripted check of every Russian «quote» in the docs against `src/`:
  - `mail.md` gives a title-only LinkedIn card as «📭 _Это только заголовок
    вакансии — описание по кнопке «🔗 Открыть пост»_», an order's as «Это
    только заголовок заказа», and its source line as «📬 LinkedIn». The card
    says «📭 Это только заголовок - описание по кнопке ниже» (`texts.TITLE_ONLY`;
    in English this branch reworded it to "Only the title came through - open
    the post for the full description") and «🟦 LinkedIn» (`texts.py:1194`,
    screen 27 of the walk).
  - `bot.md` quotes the «Отписал» answer as «Отмечено - видно только тебе»; it
    is «Отмечено: отклик отправлен. Видно только тебе. Нажми ещё раз - сниму.»
  - `stats.md:18` links `pipeline.md#the-strict-gate`, which no heading makes
    (the only broken in-repo anchor outside `docs/review-2026-11/`).
  All three predate the branch; the rest of the quotes are assembled from
  pieces the code holds.
- **Fix:** quote the texts as they are; point the link at
  `pipeline.md#the-two-gates`. Effort: S.
- **Confidence:** high (`r16/quotes.py`, `r16/anchors.py`)

### R16-006 [P3] The maps miss modules: `sources/mail/auth.py` (new) in no table, `/forget` not in the docs index
- **Where:** `README.md` Layout and Docs index (`bot.md` row); `src/tgparser/sources/CLAUDE.md` "Per platform"
- **Category:** docs
- **What:** `sources/mail/auth.py`, the parser both the forum and the LinkedIn
  DKIM checks now rest on, is named only inside `mail.md`; README's Layout has
  rows for `sources/mail/` ("IMAP reader, header filter") and
  `mail/linkedin.py` but not it, nor does the sources `CLAUDE.md`. README's
  docs index row for `bot.md` lists "the owner's view (`/users`, `/user`,
  `/ban`, `/plan`, `/broadcast`)" without `/forget` and the personal-data
  table, the first place to look for an erasure request; the `mail.md` row
  says forum topics are "picked by their headers", not that they are now
  DKIM-checked (`MAIL_FORUM_DKIM`). Older gaps of the same kind: Layout has no
  row for `delivery/account.py`, `billing.py`, `outbox.py`, `texts*.py`,
  `core/users.py`, `match.py`, `facts.py`, `niches.py` or `scripts/screens.py`.
  Every other file added by the branch (`delivery/heartbeat.py`,
  `scripts/backup.py`, `deploy/tgparser-backup.*`, `tests/test_ops.py`) is
  listed where it should be.
- **Fix:** the rows. Effort: S.
- **Confidence:** high

### R16-007 [P3] The restore steps: a second restore overwrites the first one's set-aside database, and invoice numbers repeat after a restore
- **Where:** `docs/operations.md:321–352` (Restore)
- **Category:** ops / docs
- **What:** Followed literally against `backup.py` and the units, the steps
  work (names, `~/tgparser-backups`, owner and mode of the copy, the `.lock`
  moved with the database, `-wal`/`-shm` kept apart). Two things they do not
  say: `mkdir ~/tgparser-replaced` fails the second time and the `mv` then
  silently replaces the database set aside by the first restore — possibly
  the only record of the payments made between the copy and the first
  restore. And `payments.id` (AUTOINCREMENT, its sequence restored with the
  copy) hands out again the invoice numbers made since the copy: a payer
  whose invoice was lost writes to support with «№57», and `/user` shows a
  №57 of somebody else. Heleket's order id (`tgparser-<id>-<at>`) still tells
  them apart.
- **Fix:** `mkdir ~/tgparser-replaced-$(date +%F-%H%M)`; one line: "invoice
  numbers made since the copy are issued again; find a lost payment in Heleket
  by its order id `tgparser-<number>-<unix time>`, not by the number alone".
  Effort: S.
- **Confidence:** high

### R16-008 [P3] Small wording drifts in the new texts
- **Where:** `src/tgparser/delivery/texts.py` (`forget_preview`, `help_html`), `texts_en.py`
- **Category:** copy
- **What:**
  - `forget_preview` says «иначе с /start он вернулся бы новым, с пробным
    Plus» with the plan's name written in, where every other text draws it
    from `users.TRIAL_PLAN`.
  - `/help`'s plan list says Team is «$49 в месяц» / "$49 a month"; `/tariff`
    and the Team screen say «$49 в месяц за группу» — the help is where a
    reader learns that it is per group, not per person.
  - `payment_trouble_notice` says «Платёжный сервис задержал платёж или
    вернул его» for `refund_fail` too, which is a refund that failed.
  Everything else read in both languages says the same thing in RU and EN,
  with numbers drawn from the code (see below).
- **Fix:** `plan_name(users.TRIAL_PLAN)`; «за группу» / "per group" in
  `help_html`; a line of its own for `refund_fail` or a neutral «платёж
  задержан или возвращается». Effort: S.
- **Confidence:** high

## Checked and found sound

- **Settings.** All 71 settings in `.env.example` (73 lines with the two commented-out examples) are read by the code with the
  same default (`r16/defaults.py`), each under a comment of its own or of its
  group; every variable the code reads is in `.env.example` but the scripts'
  own `SERVICE`, `REPLAY_DB`, `EVAL_DB`, `TG_DUMP_SESSION` (documented in the
  scripts and `operations.md`) and the dynamic `<NAME>_BASE_URL/_API_KEY/
  _TIMEOUT`, `WEB3CAREER_TOKEN` via `boards.py`. `test_pipeline.py` and
  `screens.py` drop every `.env.example` name plus `MODEL_*`, the provider
  triples and `TG_DUMP_SESSION`; `test_ops` unsets `SERVICE` itself. No doc
  names a setting the code no longer reads (the only hits are design plans).
  New settings checked against code: `SEND_RATE` (1–30, refused otherwise),
  `SUPPORT_CONTACT` (bad handles dropped, team's own when empty),
  `MAIL_FORUM_DKIM`, `DEDUP_HASH_WINDOW` (7×86400), `HEARTBEAT_EVERY` (≥30
  enforced in `config.validate`), `BACKUP_*`.
- **Numbers in docs.** Every backticked constant with a number beside it in
  `docs/*.md` matches the code (`r16/consts.py`): `PACE_BURST` 30, `PACE_RATE`
  1/s, `PACE_REST` 30 («полминуты»), `PER_GROUP` 3 s, `BACKOFF`
  5/30/120/600/1800, `WRITE_AGAIN` 1/5/30/60, `STOP_GRACE` 10, `ANSWER_GRACE`
  5, `notify.AGAIN` 1/2/5/10/30 min then hourly, `ADD_GAP` 5, `ADD_RETRY_GAP`
  30·n, `ADD_REPORT_EVERY` 10, `GREET_AFTER` 5, `REPORT_AGAIN` 60, the
  in-air cap `2 × rate`, `OPEN_MOST` 3, `LATE_MOST` 10, `LATE_POLL` 600,
  `UNREAD` 600, `GIVE_UP` two days («двое суток» in the alert), `POLL` 30,
  `LIFETIME` 3600 («каждый действует час»), the reuse window
  `LIFETIME - 300`, `OUTBOX_LATE` 600, heartbeat `TIMEOUT` 30, `stays_up`'s
  20 s and `RestartSec=10`, `TimeoutStopSec=30`, `RestartSteps=5`/`300`,
  `BACKUP_KEEP` 14, the timer's 01:17 UTC + `Persistent=true`, `SWEEP_PAGE`
  50, `CHAT_ALERT_AFTER` 3, `KEPT_FRESH` 60, `BODY_MAX` 64 KB, `LETTER_MAX`
  1 MB, `UNSIGNED_KINDS` 8, log ring 300 lines, `registry.ALERT_AFTER`.
- **bot.md.** The commands table against the handlers: `/support` and
  `/paysupport` one handler, answered in groups too, `/paysupport` in
  `texts.COMMANDS` in both languages and the menu; `_admin_only` refuses a
  non-admin out loud and an admin outside the DM with the quoted words;
  `/forget`'s confirm/cancel callback is admin-checked and the texts match the
  personal-data table; `/plan -<chat> free` (which `forget_running` tells the
  admin to run) is accepted for a group. The pace: `Pace` runs after the
  update-level language middleware, so «Слишком много…» is in the reader's
  language; admins and groups exempt; swept once a minute.
- **billing.md** against `billing.py`: the reuse of an open invoice, `TooMany`
  answered in a window, the invoice's «до HH:MM МСК» = row time + `LIFETIME`
  in `RECAP_TZ`, the payer's notices (`invoice_expired_notice` only on
  `cancel`, not when moved on or not taking messages; `payment_trouble_notice`
  only when money moved and the payer exists, with a support button), late
  re-reads after the open ones, `UNREAD` told once per stretch. «Тариф
  включится сам через несколько минут»: open invoices read every 30 s, an
  expired one every 10 minutes for two days — holds.
- **operations.md.** `deploy.sh` does what the Deployment section says, in that
  order (pull, sync, self-check, unit, restart, 20 s watch, rollback with
  `--keep`, backup timer only after the bot is up); the single-instance lock
  (`DB_PATH.lock`, `LOCK_EX|LOCK_NB`, before anything opens); the heartbeat's
  four conditions match `heartbeat.trouble`, the supervisor's alert text
  matches the quote; CI triggers and `--locked`/`--frozen --no-sync`.
- **sources.md, mail.md, pipeline.md, llm.md, stats.md** changed lines: the
  joins ledger seeding on upgrade (`tg_joins` filled with the quota, logged),
  the migration notes, `MAIL_FORUM_DKIM` rules (own domain alone, any other
  only with a `Message-Id` on the forum's host), `_NOTHING`/`_FLAGS` as
  documented, `REJECT_LABELS` has `no_niche` and `unknown`, the new counters
  (`too_big` shown in `/status`, not `/stats`, as stats.md says).
- **CLAUDE.md files**: `heartbeat.py`, `backup.py`, `/forget`, `forget` in
  `store.py`, `Owed`/`AGAIN` are in the tables and rules; every test the docs
  name exists.
- **The screens, both languages.** No long dash in any user or admin text of
  the walk or of the texts outside it; no Russian in the English user screens
  but the posts' own words and the model's retelling; RU and EN of every
  changed text say the same thing (trial, greeting, «Готово», invoice steps,
  payer notices, `/stop` and `/pause` with `plan_runs`, support's scam
  warning, «Беру» toasts); every limit and price in them is drawn from
  `users.allows`/`users.PRICES`, so it matches the code by construction.
  Nothing promised that the code does not do among the new texts, the three
  small drifts in R16-008 aside.

## Questions for the owner

- Is a `dump_all.py` archive ever shared outside the team (with an outside
  developer, or pasted into a model)? If so R16-001 matters more, and the
  archive itself (every post, the journal) deserves a line in
  `operations.md` on where it may go.

## Noticed outside my scope

- `/status` shows neither whether `HEARTBEAT_URL` is set nor when the last
  backup was made; the backup's failure is seen only in `systemctl` (REPORT
  item 11 says so) — R08.
- `texts.pay_soon` and the support handles go into `answerCallbackQuery`
  (limit 200 characters): a `SUPPORT_CONTACT` of five long handles overflows
  it and the tap only spins — R04.
- Telegram adapter's «{CHAT_ALERT_AFTER} попытки подряд» is grammatical only
  for 2–4 — R06.
