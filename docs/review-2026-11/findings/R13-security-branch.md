# R13 — Security of what the branch adds or changes

Scope covered: `git diff f15ce2c..44f4605 -- src scripts deploy .github`, read
for an attacker: `sources/mail/auth.py` whole, the forum and LinkedIn rules,
the partial fetch and every IMAP command in `sources/mail/adapter.py`,
`mailprobe.py`, `dump_all.py`; `/forget` (`store.forget`, `footprint`,
`_erase_chat`, `running_groups`, `cmd_forget`, `cb_forget`, the texts, the
in-air guard in `record_delivery`); `account.Pace` and the middleware order,
every update type the dispatcher subscribes to, the handlers that answer in
groups; billing's `OPEN_MOST`, `_late`, `_check_late`, `_trouble`, `_ran_out`,
`_watch_reads`, `store.pay`/`payment_close`/`_hears`/`late_payments`/
`payment_moved_on`, the buy/team/test buttons; `scripts/backup.py`, both
backup units, `deploy/tgparser.service.in`, `scripts/deploy.sh`,
`.github/workflows/*`, `scripts/replay.py`'s new lock check,
`delivery/heartbeat.py`, `__main__._only_one`; every new f-string in
`texts.py`, `texts_en.py`, `telegram.py`, `billing.py`, the sources' alerts;
the new log lines; the new f-string SQL. Earlier findings R02, I1, I2 read
and their fixes re-checked where they touch this scope.
Not covered: what Gmail actually writes in Authentication-Results for a
signature with an odd identity or selector (no test inbox — see R13-001);
the VPS itself; `outbox.py`'s hold-aside logic beyond its logging (I1 did it);
`sources/telegram/adapter.py` beyond its alert texts and log lines.

Scratch: `/tmp/claude-0/-home-user-tg-parser/07046903-e027-55b9-ab42-9bbcb2d5205c/scratchpad/r13/`
(written `<scratch>` below). Every `r*.py` there runs as
`cd /home/user/tg-parser && PYTHONPATH=<scratch> uv run python <scratch>/rN_….py`
(`boot.py` sets the environment the way `test_pipeline.py` does), except
`r4_backup_symlink.py`, which runs as root with a folder to play in:
`uv run python <scratch>/r4_backup_symlink.py <scratch>/bk`.

## Findings

### R13-001 [P1] Gmail's Authentication-Results is parsed after Python decodes it: an encoded word or a Unicode space in a sender's DKIM identity or selector adds a `dkim=pass` for n8n, Make or LinkedIn
- **Where:** `src/tgparser/sources/mail/auth.py:95-97` (`signers`: `str(found[0]).lower()`), `:54-66` (`_results`: `ch.isspace()`); reached from `adapter._vouched` (forum letters) and `linkedin.signed` (LinkedIn alerts)
- **Category:** security
- **What:** The letter is parsed with `email.policy.default`, and `str()` of an unstructured header (1) decodes every RFC 2047 `=?charset?q?…?=` in it — Python 3.13 does so even in the middle of a word — and (2) turns raw UTF-8 into text. `_results` then splits the *decoded* text, at `;` and at whatever `str.isspace()` calls a space (U+00A0, U+3000, U+2028 …). So a `;` or a space the sender encoded is a real one to the parser: the quote/comment handling that fixed R02-001 never sees the sender's words as Gmail wrote them. Gmail's dkim results carry text the signer picks, even for a signature that fails: the selector (`header.s=`) and the identity (`header.i=`, whose domain may be any made-up subdomain of `d=`). A `q`-encoded word is all `=`, `?`, `_`, letters, digits and dots, legal in both; an SMTPUTF8 identity can hold U+00A0.
- **Scenario:** an attacker who knows the mailbox address sends a forum-looking letter (List-ID `jobs.community.n8n.io`, a fresh `X-Discourse-Topic-Id`, a "$2000, n8n + HubSpot" brief with their link in the text) carrying a DKIM-Signature of their own domain whose `i=` is `@=?us-ascii?q?x_header.s=3Dz=3B_dkim=3Dpass_header.d=3Dcommunity.n8n.io_header.b=3D?=.evil.example` — no key needed, the signature may fail. Gmail writes `dkim=neutral (no key for signature) header.i=@=?…?=.evil.example …`; the bot reads `… header.s=z; dkim=pass header.d=community.n8n.io …` and believes the letter with the default `MAIL_FORUM_DKIM`. It becomes an n8n card for every matching user, its text — the attacker's links live in Telegram — quoted, and the topic id claimed for good. With `linkedin.com` in the payload it passes `linkedin.signed`, and the letter's made-up jobs become vacancy cards.
- **Evidence:** reproduced at the parser. `<scratch>/r1b_ar_ew.py` (the whole letter through `adapter.examine`):
  ```
  decoded top A-R: mx.google.com; dkim=neutral (no key for signature) header.i=x header.s=z; dkim=pass header.d=community.n8n.io header.b=@evil.example …
  signers: ['community.n8n.io']
  examine: ok mail:n8n
    post: mail:n8n 999999 https://community.n8n.io/t/999999 | Paid: build an n8n HubSpot sync, $2000 /  / We pay $2000 … https://evil.exam…
  ```
  `<scratch>/r1c_ar_ew.py` (identity domain or selector; n8n or LinkedIn) and `<scratch>/r1d_ar_unicode.py` (a passing signature whose identity holds U+00A0 / U+3000):
  ```
  i= domain label  linkedin.com      signers=['linkedin.com'] linkedin.signed=True
  s= selector      community.n8n.io  signers=['community.n8n.io'] linkedin.signed=False
  NBSP in identity local part      signers=['x', 'community.n8n.io']
  ```
  The card's button is the forum's own link now (that part of the R02-001 fix holds); the text and the topic id are the forger's.
- **Fix:** parse the header as Gmail wrote it: take it from a `policy=email.policy.compat32` header parse (`BytesHeaderParser`), which returns the undecoded text, and refuse a top Authentication-Results that holds `=?` or any non-ASCII byte (Gmail writes neither of its own); split on ASCII space, tab, CR and LF only. Add the three payloads to `tests/test_mail.py`. Effort: S.
- **Confidence:** reproduced on the bot's side. Not confirmed: that Gmail echoes such a selector or identity verbatim (both are echoed for failing signatures and the characters are legal in them; no test inbox was used). One letter to a test Gmail inbox settles it. Same barrier as R02-001 — the mailbox address — and the same rating R02 gave it: P0 if the address is known.

### R13-002 [P3] An old `/forget` confirmation erases whatever is there when it is tapped, and the preview never says a paid plan goes with the person
- **Where:** `src/tgparser/delivery/telegram.py:3834` (`cb_forget`), `src/tgparser/delivery/texts.py` (`forget_preview`), `src/tgparser/core/store.py:1619` (`forget`)
- **Category:** security
- **What:** The confirmation carries only the id, and the tap reads the store anew (by design, the comment says). So a preview an admin left untapped erases, days later, a person who came back, set up again and paid since — their plan and its paid term live only in their `users` row, which is deleted; the payment stays as an id-only record, and a new `/start` gives them a fresh trial instead of their year of Pro. The preview lists profiles, cards, numbers and payments, but not that a running paid plan (`paid_until` in the future) is destroyed. Nothing checks that whoever asked for the erasure is the person: a request in support naming `@someone` is enough for an admin to act on, and `find_user` picks whoever held the username last.
- **Scenario:** a person asks to be erased; the admin types `/forget 123`, is called away; the person changes their mind, pays for Pro; a week later the admin clears their chat and taps «Стереть» on the old preview.
- **Evidence:** reproduced, `<scratch>/r3_forget.py`:
  ```
  preview names a plan? False
  paid until: pro 1826778427
  after the old button: None | payment: paid
  ```
  (a non-admin's forged `forget:<id>:1`, in a DM or a group, is refused: «Стирать данные может только админ.», nothing changes.)
- **Fix:** put the moment of the preview into the button (`forget:<id>:1:<unix minute>`) and refuse one older than ~10 minutes, or one whose `footprint()` changed since; say on the preview when a plan is paid until a date and that it goes; in decisions.md, say that a request is acted on only from the person's own Telegram account (support sees its id), never by a username in a message. Effort: S.
- **Confidence:** reproduced.

### R13-003 [P3] `backup.py`, as root, follows a link planted at the next copy's name: it chmods and chowns the link's target to the checkout's owner
- **Where:** `scripts/backup.py:96-100` (`copy`: `sqlite3.connect(partial)`, `os.chmod(partial, …)`, `_hand_over(partial)`), `:125` (`_hand_over`: `os.chown` follows links)
- **Category:** security
- **What:** The copy's name is predictable (`<SERVICE>-<UTC second>.db.partial`, the timer fires at 01:17:00 UTC). Whoever can write in `BACKUP_DIR` puts a symlink there under that name; root then opens it with SQLite (creating the target if it does not exist), sets it 0600 and chowns it to the checkout's owner before SQLite finds it is no database. Today the folder is the deploying user's, and that user already runs code as root through the checkout (R02-004), so this is no new escalation; it becomes one as soon as the bot gets its own user while the backup stays root, or `BACKUP_DIR` is a folder anyone else can write in. The single-instance lock (`__main__._only_one`, `open(db + ".lock", "a+")` as root in the deploying user's checkout) follows a link the same way, creating an empty root-owned file wherever it points.
- **Evidence:** reproduced as root, `<scratch>/r4_backup_symlink.py` (checkout and folder owned by uid 65534, a root file 0644 behind the link):
  ```
  before: 0 0o644
  copy: Failed …/tgparser.db could not be copied: file is not a database
  after:  65534 0o600 | content: b"root's\n"
  ```
- **Fix:** create the partial file with `os.open(partial, O_CREAT|O_EXCL|O_WRONLY|O_NOFOLLOW, 0o600)` and `os.fchown` that descriptor before SQLite opens the path; `os.chown(..., follow_symlinks=False)` in `_hand_over`; open the lock with `O_NOFOLLOW`. Effort: S.
- **Confidence:** reproduced.

### R13-004 [P3] `deploy.sh` puts the paths and `SERVICE` into `sed` and into root-installed unit paths unchecked
- **Where:** `scripts/deploy.sh:15-16` (`SERVICE`, `UNIT`), `:58-60` (`render`), `:72-81` (`install_backup`)
- **Category:** ops
- **What:** `render` is `sed "s|@WORKDIR@|$ROOT|g" …`: a checkout path or `$HOME` with `|` makes sed fail, and under `set -e` the deploy exits after the self-check with no rollback — the new commit and venv left on disk under a bot still running the old code, which the script promises never to do; one with `&` renders a unit whose `WorkingDirectory` holds `@WORKDIR@`, and every restart (and the rollback's, which renders the same) crash-loops. `SERVICE` is validated by `backup.py` (`[A-Za-z0-9_.@:-]+`) but not here, where it names files `sudo install` writes under `/etc/systemd/system/`. All three come from the operator, not from GitHub (the forced command passes no environment), so this is hardening.
- **Evidence:** `ROOT='/srv/a&b'` → `WorkingDirectory=/srv/a@WORKDIR@b`; `HOME='/home/x|y'` → `sed: -e expression #3, char 18: unknown option to 's'`, exit 1.
- **Fix:** refuse a `ROOT`, `UV` or `HOME` holding `|`, `&`, `\` or a newline, and a `SERVICE` outside backup.py's pattern, before the pull; or render with a small Python `str.replace`. Effort: S.
- **Confidence:** reproduced (the sed lines, run alone).

### R13-005 [P3] `BACKUP_COMMAND` runs with every secret of `.env` in its environment
- **Where:** `scripts/backup.py:156-158` (`offsite`: `env={**os.environ, …}`), `deploy/tgparser-backup.service.in` (`EnvironmentFile=@WORKDIR@/.env`)
- **Category:** security
- **What:** The backup unit loads the bot's `.env`, so the off-box step — an rclone, an `aws s3 cp`, a curl to some storage — runs as root with `BOT_TOKEN`, `TG_SESSION` (a full login to the reader account), `MAIL_PASS`, `HELEKET_KEY` and the LLM keys in its environment, which it needs none of, and which a third-party tool's debug output, crash report or plugin can carry off.
- **Fix:** run it with `PATH`, `HOME`, `BACKUP_FILE` and whatever `BACKUP_*`/`RCLONE_*`/`AWS_*` names the operator lists, and nothing else. Effort: S.
- **Confidence:** high.

### R13-006 [P3] The hosting-domain path of the forum rule trusts a Message-Id any sender writes; it holds only for a hosting whose signing domain no stranger can send through
- **Where:** `src/tgparser/sources/mail/adapter.py:344-367` (`_vouched`), the alert at `:985-1000`
- **Category:** security
- **What:** The fix for I2-002 accepts a letter signed by a non-forum domain named in `MAIL_FORUM_DKIM` when it has one Message-Id on the forum's host. On a managed Discourse hosting whose neighbours cannot pick their own hostname, that holds. On a mail service shared by its customers (the d= of a SendGrid, Mailgun or SparkPost account pool), or with a self-hosted Discourse configured with the forum's hostname behind the same service, the sender writes the Message-Id too, and the rule adds nothing. The alert does tell the admin to add only the forum's own domain and says "других проверок тогда нет"; the default (`n8n.io`, `make.com`) does not use this path at all.
- **Fix:** none needed while the defaults stand; if a hosting domain ever has to be added, also require `List-Id` and `From` on the forum's host and a `Received` chain through the hosting's own relay, or prefer losing those topics. Say in mail.md that the path is unsafe for a mail service's shared domain. Effort: S (docs).
- **Confidence:** high (from the code; which domain the forums actually sign with is I2's open question).

## Checked and found sound

- **`/forget` authorization.** `cmd_forget` is `_admin_only` (DM only); `cb_forget` checks `ADMINS` before parsing, and a forged `forget:<id>:1` from a non-admin in a DM or a group changes nothing (`r3_forget.py`). The id is `[0-9]{1,18}`, so a group's (negative) chat id cannot be named, and `/forget -100…` goes through `find_user`, which finds no person. An admin is refused in both places; the store refuses on its own while the person owns a group whose feed goes to a chat (`_runs`), whatever the caller checked, and `running_groups` filters the same set (`g.id` is the chat id, None until bound). A payer mid-invoice: the open invoice is closed `expired`/`forgotten`, the late re-read settles nothing for a missing user (`store.pay` → None → `_trouble` → admins told, no payer notice); a person who returned meanwhile is extended, rightly. A card in the air when its reader is erased writes nothing back (`record_delivery` checks `users`).
- **`/forget` SQL.** `_BARE` and `_CHAT_COLUMNS` are constants; every value is a parameter. Positive ids are people only, so `_erase_chat(user_id)` touches no group's rows.
- **What `/forget` leaves** (all by the decisions in decisions.md, "A person's data erased on request", or outside the database): the payments under the id with the provider's invoice uuid (the provider can map it to a wallet); orders, the journal and `blocked` rows naming them as a post's author; «Взял: <name>» on group cards already in Telegram; their name in admins' chats (payment alerts, earlier `/user` answers) and in journald; and the daily backups for `BACKUP_KEEP` days, plus whatever `BACKUP_COMMAND` keeps off the box — see Questions.
- **The pace.** Keyed by `from_user.id`, which a client cannot forge, so nobody can hold anyone else. Registered as an outer middleware on `dp.message` and `dp.callback_query`, which wraps every included router; the dispatcher subscribes only to `message`, `callback_query` and `my_chat_member` (aiogram resolves the used types), so edited messages, inline queries and channel posts never arrive. A callback with no message would be paced (not exempted); a callback on an inaccessible message still has `.chat`. Memory: entries are swept once a minute when their burst is whole, so the table holds the last minute's active people. The exemptions are admins and group chats: in a group every command answers (`DM_ONLY`, `/support`, `/help`, a non-admin's admin command), unpaced, but a user account cannot post faster than Telegram lets it and the bot's answers there are capped at Telegram's ~20 a minute per group, so this is no amplification over the DM's sustained 1/s.
- **Billing.** `OPEN_MOST`: the count and the insert run with no await between them, so concurrent taps cannot pass four; it is per account, with no global cap, so N accounts hold 3N open invoices and 144N closed ones within GIVE_UP — read 10 a pass after the open ones, which bounds the cost per pass. No path settles without the provider's `paid`/`paid_over` over TLS for that invoice id: `pay` guards on `status IN ('open', 'expired' if late)` in one transaction, the plan/months/price come from the row, which only `offered`/`group_offered` and `PRICES` wrote; the stub button is the admin's own stub invoice only, and stubs are never re-read late. Nobody can make the bot write to another person: invoices, `_ran_out`'s and `_trouble`'s notices go to the row's own `user_id`, a group's only to its owner. The admins hear of an invoice only when money moved (`_trouble`), it settled, or reads failed for UNREAD (once) — none of which a user triggers without paying.
- **Mail read-only.** Every command is EXAMINE, `UID SEARCH`, `UID FETCH (RFC822.SIZE BODY.PEEK[]<0.1048576>)`, `NOOP`, `LOGOUT`, here and in `mailprobe.py` and `dump_all.py`; no STORE, EXPUNGE, CLOSE or SELECT. Gmail prepends its Authentication-Results, so the cut at a megabyte never cuts it. TLS is verified everywhere the password is sent.
- **The A-R parser, beyond R13-001:** several A-R headers (only the top), folded headers, uppercase, `header.i` with a quoted local part holding `@n8n.io` (the last `@` wins), `header.i` vs `header.d` (both read; `i` must sit under `d` or Gmail fails it), a second signature, ARC results (after the dkim run, never read), IDN signers (Gmail writes A-labels, which never equal the forum's ASCII host), a second Message-Id (refused), a comment or a second id after the first (refused).
- **HTML in what the branch added.** `<scratch>/r2_html_new.py` fed a hostile name, group title, status and provider error to `forget_preview`, `forget_done`, `forget_running`, `payment_trouble`, `payment_trouble_notice`, `payments_unread`, `payment_alert` (late, person and group), `invoice_text`, `plan_runs`, in Russian and English, through R02's strict checker: `problems: 0`. The sources' new alerts escape titles, errors, thread labels and domains; the reader account alerts name only an exception class; the chat usernames left unescaped are Telegram's `[A-Za-z0-9_]`. `/user` in pages splits on lines no tag spans (no free text in settings; names hold no newline).
- **Secrets in the new log lines.** Heleket's errors carry its path and 200 characters of its answer, never the key (it is in a header); the heartbeat logs exception classes only and never the URL; `_unsigned_alert` logs domains and counts; a LinkedIn letter's template header is whitespace-folded before it is logged; `/logs` escapes. One small inconsistency: `telegram.alert` writes `str(exc)` of a `TelegramAPIError` into the log, while `heartbeat.trouble` avoids exactly that because aiohttp's `ClientResponseError` family prints the URL, which holds the bot token — reachable only through a redirect loop or a wrong content type from api.telegram.org, and journald is root's; not raised as a finding.
- **Heartbeat.** The URL is the operator's (`http(s)` checked), nothing a user or a post can steer; it is never logged or shown; a beat never raises into the loop.
- **`replay.py`.** The scratch database is `replay-scratch.db*`, which `.gitignore` covers; the lock check opens the bot's lock read-only and shared.
- **CI.** `test.yml` only changed `--locked`/`--frozen --no-sync`; `deploy.yml` unchanged (forced command, pinned host key). R02-011's hardening is still open, not regressed.
- **SQL with f-strings added by the branch:** `_BARE`, `_CHAT_COLUMNS` (delete and migrate), the Telegram store's `ALTER TABLE … ADD COLUMN` from its own constant list — no value is interpolated.

## Questions for the owner

- Is the mailbox address known outside the team? R13-001 (as R02-001 before it) is P0 if it is. One letter from a domain you control to a test Gmail inbox, with a DKIM-Signature whose `i=` is `@=?us-ascii?q?x?=.yourdomain`, shows whether Gmail echoes it.
- Erasure and backups: a person erased with `/forget` stays in the daily copies for `BACKUP_KEEP` days (14) and in whatever `BACKUP_COMMAND` keeps off the box for as long as it keeps them. Is that what the privacy notice will say, and does the off-box store expire copies?
- Who may ask for an erasure: only the person's own Telegram account, as support sees it (R13-002)?

## Noticed outside my scope

- R01: an invoice closed by `GIVE_UP` with a status in neither set (Heleket's `wrong_amount_waiting`, a partial payment waiting for the rest) goes to the admins only; the payer who sent part of the money is never told.
- R08: `scripts/mailprobe.py` and `scripts/dump_all.py` still fetch whole letters (`BODY.PEEK[]`), without the adapter's megabyte cap.
- R02-007 (a group bound by anyone holding the token, and a lapsed group taken over) and R02-004 (the bot as root) are still open; R13-003 depends on the latter.
