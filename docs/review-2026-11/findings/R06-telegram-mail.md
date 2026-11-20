# R06 — Sources: Telegram over MTProto, and the mailbox

Scope covered: read in full — `sources/telegram/adapter.py`, `sources/telegram/store.py`,
`scripts/login.py`, `sources/mail/adapter.py`, `sources/mail/linkedin.py`,
`sources/mail/store.py`, `scripts/mailprobe.py`, `scripts/capture.py`, `docs/sources.md`,
`docs/mail.md`; the parts of `core/registry.py` (supervise, alerts), `core/logs.py`,
`scripts/replay.py` (dump), `scripts/dump_all.py` (session guard, mail part),
`deploy/tgparser.service.in`, `delivery/telegram.py` (`/add`, `_open_link`) that my
scope touches; Telethon 1.44's `start()`, `get_me()`, update loop and message box.
Tests grepped, not read whole: `tests/test_telegram_source.py`, `tests/test_mail.py`,
`tests/test_linkedin.py`. Not covered: `docs/linkedin-alerts-plan.md` beyond its
header table; live behaviour of Gmail (whether it echoes a quoted envelope sender,
whether a forged forum letter lands in INBOX rather than spam) and of Telegram
(AUTH_KEY_DUPLICATED, flood thresholds) — nothing was sent to either.

Repro scripts are in the reviewer's scratch directory
`/tmp/claude-0/-home-user-tg-parser/07046903-e027-55b9-ab42-9bbcb2d5205c/scratchpad/r06/`
(`boot.py` sets the same environment `test_pipeline.py` sets). Run each as
`cd /home/user/tg-parser && PYTHONPATH=. uv run python <scratch>/rN_*.py`.

## Findings

### R06-001 [P1] Any letter with a forum's `List-Id` becomes an order, with a link of the sender's choosing, and can pre-claim real topics for good
- **Where:** `src/tgparser/sources/mail/adapter.py:267` (`forum_of`), `:353` (`link_of`), `:390` (`examine`), `:729` (`_handle` → `claim_topic`)
- **Category:** security
- **What:** A forum letter is recognised by its headers alone — `List-ID` containing `jobs.community.n8n.io` (a substring test), `X-Discourse-Post-Id`, `X-Discourse-Topic-Id` — and nothing checks who sent it: no `Authentication-Results`, no DKIM, not even `From`. All of those headers are written by the sender. The card's link is the first URL in `List-Archive`, whatever its host. The LinkedIn path got a DKIM check for exactly this reason ("without it a letter with a forged From would become an order", `linkedin.py:114`); the forum path, which is the easier one to forge, has none.
- **Scenario:** anyone who knows or guesses the mailbox address (`MAIL_USER`; an e-mail address is not a secret — the forum staff, any breach of the forum, the personal Gmail that forwards LinkedIn, anyone the owner ever wrote from it) sends a plain letter from their own domain (which passes Gmail's spam checks with its own SPF/DKIM) with those headers and a convincing job text. (1) It is queued like a real topic; stage 1/2 see a well-written order and pass it; every user whose niche matches gets a card whose «🔗 Открыть пост» opens the attacker's page (a "portfolio form", a fake n8n login, a crypto "escrow"). (2) Quieter: letters carrying the next N topic ids of the n8n Jobs board (they are sequential and public) with junk text are claimed in `mail_seen` whatever the models make of them, and `mail_seen` is never pruned — every real topic with those ids is then a `dupe` forever, i.e. the board goes silent with nothing alerted. Each forged letter is also a stage-1 call (cost), up to `MAIL_BATCH`=50 a minute.
- **Evidence:** `r1_forged_forum.py` with `forged_forum.eml` (From `noreply@n8n-community-mail.example`, `List-Archive: <https://community-n8n.example/...>`), through the real `pipeline.sink`:
  ```
  verdict: ok | feed: mail:n8n
  post.url: https://community-n8n.example/t/hubspot-sync/99999
  card button opens: https://community-n8n.example/t/hubspot-sync/99999
  _handle -> queued | pending rows: 1
  genuine topic 100000 after a forged pre-claim -> dupe
  ```
- **Fix:** (a) accept a forum letter only when Gmail's top `Authentication-Results` (the same parsing as `linkedin.signed`, made stricter per R06-00x) has `dkim=pass` for that forum's signing domain — read the real `d=` off a few letters with `scripts/mailprobe.py --all` (Discourse-hosted forums may sign as the forum host or as the hosting provider; pin whichever it is per `Forum`); verdict `unsigned`, journalled and counted like `li_unsigned`. (b) Build the link from `forum.base + /t/<topic id>` only, or accept `List-Archive` only when its host equals `urlsplit(forum.base).netloc`. (c) Make `List-ID` an exact match of the `<...>` id, not a substring. Effort: S–M (needs one look at real letters).
- **Confidence:** reproduced (the acceptance and the link); Gmail delivering such a letter to INBOX is not tested, but nothing in the code relies on it not doing so.

### R06-002 [P1] The IMAP connection does not verify Gmail's certificate: the app password goes to whoever answers
- **Where:** `src/tgparser/sources/mail/adapter.py:499` (`_connect`: `imaplib.IMAP4_SSL(HOST, PORT, timeout=TIMEOUT)`); the same in `scripts/mailprobe.py:94` and `scripts/dump_all.py` (its mail part)
- **Category:** security
- **What:** `imaplib.IMAP4_SSL` without `ssl_context=` uses `ssl._create_stdlib_context()`, which is the *unverified* context (`CERT_NONE`, `check_hostname=False`) — PEP 476 made only HTTPS verify by default. So TLS here protects against nobody on the path: any server that answers on `imap.gmail.com:993` (DNS poisoning, a hostile hop at the VPS provider, a compromised resolver) gets `LOGIN <MAIL_USER> <MAIL_PASS>` in clear inside its own TLS, and can feed the reader any letters it likes (see R06-001 for what a letter can do).
- **Scenario:** an on-path attacker between the VPS and Gmail captures the Gmail app password once. An app password is full IMAP/SMTP access to the mailbox: every letter, the forum accounts' password resets, sending mail as the owner — and it stays valid until someone thinks to revoke it.
- **Evidence:** `r3_imap_tls.py` — a local TLS server with a self-signed certificate for `not-imap.gmail.com`, `mail.HOST` pointed at it:
  ```
  connected despite a self-signed cert for another host: True
  the fake server received: ['MAJO1 LOGIN owner@example.com "app-password-1234"']
  ssl context verify_mode: 0 check_hostname: False
  ```
- **Fix:** `imaplib.IMAP4_SSL(HOST, PORT, ssl_context=ssl.create_default_context(), timeout=TIMEOUT)` in the adapter, `mailprobe.py` and `dump_all.py`; a check in `tests/test_mail.py` that the context verifies. Effort: S.
- **Confidence:** reproduced

### R06-003 [P1] One letter of about a megabyte freezes the whole bot for most of an hour, and again after every restart
- **Where:** `src/tgparser/sources/mail/adapter.py:242` (`_TRAILING_RULE`, used by `strip_footer`), `:245`/`:332` (`_SCRIPTS`, `_TAGS_HTML` in `body_text`'s HTML fallback); called from `examine()` at `:654`, i.e. on the event loop
- **Category:** reliability / security
- **What:** `_TRAILING_RULE = (?:\n\s*-{3,}[ \t]*)+\Z` is quadratic on a run of `\n---` lines that does not end the text, and `<(script|style)\b.*?</\1>` (DOTALL) and `<[^>]+>` are quadratic on unclosed openers. Every forum letter's plain text goes through the first; an HTML-only one through the other two (`paid_text` and `_journal` run them again). `_handle` calls `examine()` directly on the asyncio loop, so while a letter is being stripped nothing else in the process runs: no bot updates, no outbox, no other source, no alert. The cursor moves only after the letter is handled, so a restart reads the same letter and freezes again; the bot never deletes it, and nothing says which letter it is.
- **Scenario:** a forged forum letter (R06-001 — only `List-Id`, `X-Discourse-Post-Id` and a topic id are needed to reach `body_text`) whose body is ~1 MB of `\n---` lines: by the measured curve about 40 minutes of a dead bot per read; 5 MB is most of a day; Gmail accepts up to 50 MB. No watchdog (`WatchdogSec`) notices a frozen loop.
- **Evidence:** `r9_html_redos.py`, `examine()` on one letter:
  ```
  plain ---  k=  5000 letter=    20 KB examine()    0.97 s
  plain ---  k= 10000 letter=    39 KB examine()    3.53 s
  plain ---  k= 20000 letter=    78 KB examine()   13.19 s
  <script x  k=  8000 letter=    63 KB examine()    2.57 s
  <script x  k= 16000 letter=   125 KB examine()   12.03 s
  bare <     k= 16000 letter=   125 KB examine()    5.33 s
  ```
- **Fix:** run `examine` (and `_journal`) in `asyncio.to_thread`, so a slow letter costs the mailbox and not the bot; cut the body to a bound (a forum post is a few KB — 64 KB is generous) before any regex; replace `_TRAILING_RULE` with a line loop (pop trailing lines that are blank or only dashes) and the HTML strip with `html.parser.HTMLParser` collecting `handle_data` outside script/style. A test with a 200 KB hostile body and a time bound. Effort: S.
- **Confidence:** reproduced (the timings; the 1 MB figure is extrapolated from the quadratic curve)

### R06-004 [P1] A Telegram chat that can no longer be read — or the whole account restricted — stays green: nothing is counted or alerted, and its orders stop for good
- **Where:** `src/tgparser/sources/telegram/adapter.py:330` (`_catch_up`: `except RPCError: log.exception`, `except ValueError: log.error`), `:353`/`:414` (`_poll_loop`, `_sweep_loop` call `registry.beat` after every round whatever happened in it); no `vitals()`, no `store.bump_platform` anywhere in the adapter
- **Category:** reliability / ops
- **What:** every per-chat failure is a log line and nothing else, and the round still beats, so `/status` shows Telegram 🟢 "успешный опрос N с назад". Reddit and HN count `err:*` and alert; the mailbox alerts after `MAIL_ALERT_AFTER`; Telegram does neither. This is the main source, and it violates "no post is lost silently".
- **Scenario:** (1) a chat bans or kicks the reader — the classic fate of a silent account in job chats, and automatic under captcha bots a few minutes after a `/add` join — `CHANNEL_PRIVATE` on every poll and sweep, forever. (2) A basic group that grows past 200 members is migrated to a supergroup with a new id: the stored peer still reads (nothing new ever comes), live updates arrive under the new id and `_on_new` ignores them — silent with no error at all. (3) The account is frozen/limited by Telegram (`FROZEN_METHOD_INVALID`, a 420 that is an `RPCError` and not a 401, so Telethon does not disconnect): every chat fails, every round beats. (4) A `FloodWaitError` above 120 s puts the poll loop to sleep for its length (up to a day), and the sweep's beat keeps `/status` green meanwhile. Each case also writes a traceback per chat per round (every 75 s) into the 300-line `/logs` ring, pushing everything else out.
- **Evidence:** `r5_tg_dead_chat.py` (fake client: one chat raises `ChannelPrivateError`, then every call raises `FrozenMethodInvalidError`; ~5 s of `_poll_loop`):
  ```
  kicked chat: last_ok set: True | error: None | alerts: 0 | tracebacks logged: 3
  whole account frozen: last_ok set: True | error: None | alerts: 0 | tracebacks logged: 6
  ```
- **Fix:** count failures per chat (in `sources`: `fails`, `last_error`, `last_ok_at`) and per platform (`store.bump_platform(NAME, "err:<class>")`); after N consecutive failures of one chat alert once with its title and the error, mark it ⚠️ in `/list` and say it in a `vitals()`; when every chat of a round fails, do not `beat` (or raise, so the supervisor alerts). Handle `ChannelPrivateError`/`ChannelInvalidError` and a `MessageActionChatMigrateTo` in the history (rewrite the row to the new id). Log the traceback once per chat, not per round. Effort: M.
- **Confidence:** reproduced (1, 3); high from reading (2, 4)

### R06-005 [P2] A logged-out, revoked or banned reader account is reported as "EOFError: EOF when reading a line"
- **Where:** `src/tgparser/sources/telegram/adapter.py:187` (`await client.start()`)
- **Category:** ops / reliability
- **What:** `client.start()` with no arguments is Telethon's interactive login: when the session no longer works (any 401 — `AUTH_KEY_UNREGISTERED` after "terminate other sessions" on the owner's phone, `SESSION_REVOKED`, `USER_DEACTIVATED_BAN`) `get_me()` returns `None` and Telethon calls `input('Please enter your phone (or bot token): ')`. Under systemd stdin is `/dev/null`, so the run dies with `EOFError`, the supervisor restarts it every ≤5 min forever, and the admins' alert names `EOFError` — nothing about the account, the ban or what to do. A session revoked mid-run takes the same path once Telethon's update loop hits the 401 and disconnects. (Run by hand in a terminal on the VPS, the same start() would sit waiting for a phone number with no alert at all.) The rest of the process does keep running — that part holds.
- **Scenario:** the owner, cleaning up devices, taps "Terminate all other sessions" on the phone; or Telegram bans the account. Orders from every chat stop; the alert says `EOFError`, `/status` says the same; the fix (mint a new `TG_SESSION` with `scripts/login.py`, or a new account) is not suggested anywhere.
- **Evidence:** `r4_tg_logged_out.py` (fake client whose `get_me` returns `None`, as Telethon does on any 401; stdin from `/dev/null`):
  ```
  Please enter your phone (or bot token): source telegram crashed
  EOFError: EOF when reading a line
  restarts: 6 | error: EOFError: EOF when reading a line
  alert sent to admins: 🚨 <b>Источник telegram не держится</b> | 2 падений подряд, заказы оттуда не идут. | | <blockquote expandable>EOFError: EOF when reading a line</blockquote> | | Подробности: /status
  ```
- **Fix:** `await client.connect()`, then `me = await client.get_me()`; if `None`, raise a clear error ("сессия TG_SESSION не авторизована: аккаунт вышел, сессию отозвали или аккаунт забанен — новая через scripts/login.py") and back off long (an hour), alerting once; never call `start()` without callbacks in the service. Effort: S.
- **Confidence:** reproduced

### R06-006 [P2] `replay.py dump` runs the bot's own `TG_SESSION` beside the running bot; nothing stops a second process on the session
- **Where:** `scripts/replay.py:66` (`dump`: `await reader.client.start()` with `tg.SESSION` from the sourced `.env`); `src/tgparser/__main__.py` (no single-instance lock); `docs/operations.md:49` (`SERVICE=` "deploy a second instance under another unit name")
- **Category:** ops / reliability
- **What:** the project knows that a second client on `TG_SESSION` can get the key revoked (`AUTH_KEY_DUPLICATED`, `registry.py:102`, `dump_all.py:76`) and `dump_all.py` refuses to run while the unit is up. `replay.py dump` has no such check, and its own docstring invites exactly that use: "capture (needs a working TG_SESSION)" and "safe to run with the production .env sourced". Nothing in the bot itself refuses to start next to another copy (a manual `python -m src.tgparser` while the unit runs, or `SERVICE=other ./scripts/deploy.sh` from the same checkout — the rendered unit reads the same `.env`).
- **Scenario:** an admin captures a chat for prompt tuning from a laptop with the production `.env` sourced while the VPS bot runs: two IPs on one auth key; if Telegram revokes it, the Telegram source is down (and reported as R06-005's `EOFError`) until a new session is minted on a phone.
- **Fix:** in `replay.py dump`, the `dump_all.py` guard (refuse `TG_SESSION` while the unit is active; prefer `TG_DUMP_SESSION`); in `__main__`, an exclusive `fcntl.flock` on `DB_PATH + ".lock"` taken before any source starts, exit with a clear message when held. Effort: S.
- **Confidence:** high (missing guard); the revocation itself is the project's own documented behaviour, not reproduced

### R06-007 [P2] In a live chat, a message whose update was missed or whose handler failed is lost once the next update lands
- **Where:** `src/tgparser/sources/telegram/adapter.py:433` (`_on_new` → `_offer` → `tg_store.set_cursor`), `:414` (`_sweep_loop` reads only above the cursor), `store.py:79` (`set_cursor` keeps the maximum)
- **Category:** correctness
- **What:** the live chats' cursor is a high-water mark moved by every update. The sweep, "the safety net for missed updates", reads from that cursor up, so it recovers only a gap at the tail; a message below the cursor is never read again. Two ways one gets there: (a) the handler raises for it (a sink write that fails — Telethon logs "Unhandled exception" and carries on, nothing is counted), then the next message moves the cursor past it; (b) its update never arrives — Telethon's message box returns *nothing* for a `ChannelDifferenceTooLong` (`telethon/_updates/messagebox.py:774`, "nothing is returned"), and the next live update jumps the cursor.
- **Scenario:** a busy chat during a network hiccup, or a moment of `database is locked`: the orders in between never reach anyone, and nothing records that they existed.
- **Evidence:** `r7_tg_live_gap.py` — 101's handler raises, 102 arrives, 103's update is never delivered, then one sweep:
  ```
  handler for 101 raised: database is locked
  cursor after the updates: 102
  delivered after a sweep: ['102', '103']
  ```
- **Fix:** for live chats keep a separate "read through" cursor that only the backlog/sweep advance (contiguously, from history), and let updates hand posts over without moving it; the sweep then re-reads from it and the claim ledger drops the repeats — the rule the sources' `CLAUDE.md` already states ("when unsure, read again"). At least catch exceptions in `_on_new` and leave the cursor untouched. Effort: M.
- **Confidence:** reproduced (a); high (b) from Telethon's source

### R06-008 [P2] A mail cycle holds up to 50 whole letters, attachments included, in memory before reading the first: ~1.1 GB for 50 × 20 MB
- **Where:** `src/tgparser/sources/mail/adapter.py:561` (`_fetch`: `BODY.PEEK[]`), `:602` (`_read_new` collects the whole batch), `:785` (`_cycle`)
- **Category:** reliability / performance
- **What:** every letter in the folder — not only forum and LinkedIn mail — is fetched whole and parsed whole (`email.message_from_bytes`) before its `From`/`List-Id` are looked at, and a batch of `MAIL_BATCH`=50 is held at once. Forum and LinkedIn letters are tens of KB; anything with attachments is megabytes.
- **Scenario:** 50 letters with 20 MB attachments land (somebody flooding a known address, or a human inbox that receives files — "the inbox is still read from a phone"). On a 1–2 GB VPS the process is OOM-killed; the cursor has not moved, so after the restart the same batch is fetched again: a crash loop of the whole bot, Telegram and delivery included.
- **Evidence:** `r8_mail_big_batch.py <n> <MB>` (fake IMAP connection, the real `_cycle`): `1 letters x 20 MB: +131 MB`, `10 letters x 20 MB: +314 MB`, `50 letters x 20 MB: peak RSS grew by 1125 MB`.
- **Fix:** fetch `(RFC822.SIZE BODY.PEEK[HEADER])` first, decide by headers, fetch the body only for forum/LinkedIn letters and only under a size cap (say 1 MB; above it journal `too_big` and move on); process letter by letter instead of holding the batch. Effort: S–M.
- **Confidence:** reproduced (memory); plausible (OOM on the production VPS — its RAM is not in the repo)

### R06-009 [P2] The 3-joins-a-day guard counts rows still on the list, so `/remove` gives joins back and failed joins are never counted
- **Where:** `src/tgparser/sources/telegram/store.py:71` (`joins_today`), `adapter.py:543` (`add`), `:481` (`_add_by_invite`), `:554` (`drop` deletes the row, the account stays in the chat)
- **Category:** ops (ban risk)
- **What:** `joins_today()` is `COUNT(*) FROM sources WHERE mode='live' AND added_at > now-86400`. A join whose follow-up `get_messages` fails ("Вступил, но читать не выходит", or `JoinChannelRequest` succeeding and the read refused) leaves no row; `/remove` of a fresh live chat deletes its row. Either way the account has joined and the quota does not know. `/add` of a list (`ADD_GAP` 5 s) makes this easy to hit by accident.
- **Scenario:** an admin adds three private chats, removes two that turned out useless, adds three more, retries a couple that failed — a dozen joins in an afternoon on an account whose whole defence against a spam ban is "3 a day". Membership also only grows (no leave on `/remove`, by design), towards the 500-channel cap, past which every join answers `ChannelsTooMuchError`.
- **Evidence:** `r6_join_quota.py` (fake client): three rounds of add 3 / remove 3, then five adds whose read fails → `actual JoinChannel requests sent: 14 | joins_today() = 0`.
- **Fix:** a `tg_joins (at)` ledger written right before each `JoinChannelRequest`/`ImportChatInviteRequest`, counted by `joins_today()`, never deleted by `/remove`. Effort: S.
- **Confidence:** reproduced

### R06-010 [P2] A forum that stops mailing is indistinguishable from a quiet board: no silence alert
- **Where:** `src/tgparser/sources/mail/adapter.py:888` (`_li_health` exists for LinkedIn only), `:941` (`vitals`: "последнее письмо" is any letter)
- **Category:** ops
- **What:** LinkedIn got a 36-hour silence alarm because "silence looks exactly like a quiet day". The forum feeds have the same failure modes and none: Gmail filing the forum's letters as spam (only `INBOX` is read), Discourse disabling e-mail to the account after bounces or a changed notification level, the "Watching First Post" subscription reset, the account suspended. n8n Jobs posts several topics a day, so two days without one is a signal.
- **Fix:** per forum, `last_at` of its last letter of any verdict; alert once past a per-forum quiet threshold (e.g. 48 h for `n8n`, longer for `make`), and show it in `vitals()`. Effort: S.
- **Confidence:** high

### R06-011 [P3] `linkedin.signed()` splits Gmail's header on `;` before removing comments and without regard to quoting
- **Where:** `src/tgparser/sources/mail/linkedin.py:114` (`signed`)
- **Category:** security (hardening)
- **What:** `rest.split(";")` runs before `_COMMENT.sub`, so a `;` inside a comment or a quoted value cuts it in two and the half after it is read as a result of its own. Gmail echoes sender-chosen text into its top header (the envelope sender in the SPF comment and `smtp.mailfrom`, a DKIM `i=` local part); a quoted local part may legally contain `;` and spaces.
- **Evidence:** `r2_li_signed.py` — an `Authentication-Results` as Gmail would write it for a forged letter with envelope sender `"x; dkim=pass header.d=linkedin.com y"@evil.example`:
  ```
  genuine                  signed() = True
  forged, plain sender     signed() = False
  forged, quoted sender    signed() = True
  ```
- **Why only P3:** `linkedin.com` publishes DMARC `p=reject`, so Gmail should refuse or spam-folder a forged `From` before it reaches `INBOX`; whether Gmail echoes such a local part verbatim was not tested. It is the second line of defence, and the forum path (R06-001) is wide open anyway.
- **Fix:** strip comments (honouring quotes) first, then split on `;` outside quoted strings; match `header.d=` (not `i=`) against the exact domain; better, require `dmarc=pass` with `header.from=linkedin.com` as well. Effort: S.
- **Confidence:** reproduced (parser); plausible (end to end)

### R06-012 [P3] Edits and deletions in Telegram chats are never followed
- **Where:** `src/tgparser/sources/telegram/adapter.py:178` (only `events.NewMessage()`), cursors move past a message once read
- **Category:** correctness
- **What:** a brief posted as "Ищу разработчика, детали ниже" and edited a minute later to carry the task, the budget or the contact is read as first posted; a scam that the chat's moderators delete a minute later has already gone out as a card, and stays.
- **Fix:** at least for live chats, `events.MessageEdited` within a short window re-offering the post (a new `external_id` such as `<id>:e`, or an update of a still-pending one), and `events.MessageDeleted` marking the order so later deliveries skip it. A product decision as much as code. Effort: M.
- **Confidence:** high

### R06-013 [P3] `/add` and `/remove` answers put chat titles into HTML messages unescaped
- **Where:** `src/tgparser/sources/telegram/adapter.py:129` (`_join_limit_msg`), `:461`/`:465` (`_register`), `:535`, `:550`, `:561` (`drop`); the bot's default `parse_mode` is HTML (`delivery/telegram.py:138`)
- **Category:** ux / correctness
- **What:** a chat titled `Jobs <3` or `<Dev> remote` makes Telegram refuse the answer ("can't parse entities"): a single `/add` then answers nothing although the chat was added, a list's report page is lost. A chat owner can also put markup (a link) into the admin's message. `describe()` escapes; these do not.
- **Fix:** `html.escape` the title and the reference in every string `add`/`drop` return. Effort: S.
- **Confidence:** high

### R06-014 [P3] A transient read failure during `/add` of a public chat makes the account join it
- **Where:** `src/tgparser/sources/telegram/adapter.py:539` (`add`: any `RPCError` from `get_messages` → join)
- **Category:** ops (ban risk)
- **What:** "readable without joining?" is decided by whether one `get_messages` raises any `RPCError` — a `FloodWaitError` over 120 s, a server error or a timeout included — and the answer is to join, use a quota slot and read it live from then on. During a flood wait on history every public chat added gets joined (and the 4th answers the misleading "читается только изнутри").
- **Fix:** join only on the errors that mean "members only" (`ChannelPrivateError`, `ChatAdminRequiredError`, …); answer `registry.Later` on flood waits and server errors. Effort: S.
- **Confidence:** high

### R06-015 [P3] A new `UIDVALIDITY` drops the letters that arrived since the last cycle without a count or an alert
- **Where:** `src/tgparser/sources/mail/adapter.py:590` (`_read_new` re-baselines at the newest uid)
- **Category:** reliability
- **What:** re-baselining is right (old uids mean nothing), but letters that arrived between the last good cycle and the change are skipped with an INFO line only. Rare on Gmail's INBOX; the sources' `CLAUDE.md` asks for skipped reads to be counted and alerted.
- **Fix:** on a validity change, `UID SEARCH SINCE <date of last read>` in the new numbering and read those (the topic ledger drops repeats), or at least `bump_platform("mail", "rebaseline")` and alert. Effort: S.
- **Confidence:** high

### R06-016 [P3] The probes' outputs are not ignored by git
- **Where:** `.gitignore` (has `*.eml`, `dump-*`, not `*.jsonl` or `replay.db`); `docs/mail.md:118`, `scripts/replay.py:5` write `mail.jsonl`, `li.jsonl`, `samples.jsonl`, `replay.db` into the repo root
- **Category:** legal / ops
- **What:** chat captures carry people's usernames and messages, forum captures forum handles, `replay.db` the journal of all of it; a `git add -A` on the VPS or a laptop commits them to a repository a push to `main` deploys.
- **Fix:** add `*.jsonl` (or the named files) and `replay.db*` to `.gitignore`, or default the outputs into `dump-*`. Effort: S.
- **Confidence:** high

### R06-017 [P3] Polled chats are uncapped: past ~75 of them the account reads history once a second, around the clock
- **Where:** `src/tgparser/sources/telegram/adapter.py:363` (`gap = max(1.0, POLL_INTERVAL / len(sources))`)
- **Category:** ops (ban risk) / performance
- **What:** each round is one `GetHistory` per polled chat, spaced to fill `POLL_INTERVAL`, with a 1 s floor; nothing limits how many chats `/add` may put into poll mode. At 200 chats a round lasts 200 s (latency ×2.7) and the account makes 86 400 history reads a day from one IP, as a user account never joined to any of those channels — the scraping pattern Telegram rate-limits first. Flood waits there then also hit the live sweep, which shares the account.
- **Fix:** a cap on polled chats (and a warning in `/add` near it), or a slower interval that scales with their number; an `/status` line with the round's real length. Effort: S.
- **Confidence:** plausible (Telegram's thresholds are not public)

## Checked and found sound

- **The mailbox is read-only.** Grepped the adapter, `mailprobe.py` and `dump_all.py` for `STORE`, `EXPUNGE`, `CLOSE`, `COPY`, `MOVE`, `APPEND`, flag changes and `.select(`: the only commands sent are `LOGIN`, `EXAMINE` (`select(..., readonly=True)`, which imaplib sends as `EXAMINE`), `UID SEARCH`, `UID FETCH (BODY.PEEK[])`, `NOOP` and `LOGOUT`. `_close` and both scripts log out and never `CLOSE`. A test asserts the read-only open.
- **The mail cursor never walks past a letter:** it moves per letter after `_handle`; a refused `FETCH` stops the cycle and is bounded by `MAIL_RETRIES`; `UIDVALIDITY` is read from the `EXAMINE` response and a missing one fails instead of re-baselining; an empty inbox baselines at 0 so the first letter is delivered; the `n:*` range quirk is filtered.
- **Topic and role claims are written after the sink**, `unseen` before it, so a failing sink loses nothing and a second read finds the sink's own claim (`dupe`), as documented.
- **Charsets, quoted-printable, RFC 2047 subjects, HTML-only and attachment letters** parse: `_get` and `body_text` catch `LookupError`/`UnicodeError` and salvage bytes; `get_body` skips attachments; an unparsable letter is `unparsable`, not a crash. (Their cost is R06-003 and R06-008.)
- **LinkedIn trust, apart from R06-011:** only the top `Authentication-Results`, only when its authserv-id is `mx.google.com` (which Gmail prepends, so a sender's own copy sits below it); comments dropped; the signer must be `linkedin.com` or end in `.linkedin.com` (`linkedin.com.evil.com` and `evillinkedin.com` fail); an unsigned letter queues nothing and its alert id is not believed; card links are rebuilt from the job id, so a letter's tracked or tokenised links never reach a card, the journal or the models; the footer with the owner's name is cut before parsing; the `Manage alerts:` login link is dropped. A DKIM-replayed genuine alert can only bring real LinkedIn jobs with `linkedin.com` links.
- **The Telegram session never reaches a log, an alert or `/status`:** it is read from the environment only, passed to `StringSession`, never printed (outside `scripts/login.py`, run locally, whose whole output it is); supervisor alerts carry `type: message` of Telethon errors, which name the request, not the key; `logs.py` keeps only the first line of a message. `validate()` refuses to start without it.
- **Telegram restarts and catch-up:** the client is disconnected however `run` ends; on each start `_backlog` reads every live chat from its cursor page by page before taking its updates; poll chats catch up 100 a round; the cursor moves past media and service messages (`raw_text` is `None` for them, handled); `access_hash` is stored, so peers resolve after a restart, and an unresolvable one is skipped, not fatal; `FloodWaitError` ≤ 120 s is slept by Telethon, longer ones per chat; a `TaskGroup` cancels all loops when one fails; a disconnect raises so the supervisor restarts cleanly; `SOURCES=telegram,telegram` is refused; `dump_all.py` refuses to share the bot's session.
- **Albums and captions:** a caption is `raw_text` of its message; the album's other pictures are journalled as `no_text` with the album id, so a captionless brief is countable.
- **`/add` and `/remove` are admin-only** (`_admin_only`), paced 5 s apart in a list, answer while the reader is offline, and `/remove` works locally for a chat that can no longer be resolved; only membership-requiring chats are joined (but see R06-009, R06-014).
- **The rest of the process survives a Telegram failure:** each source runs under `registry.supervise`; a dead Telegram account takes down its adapter only (but see R06-005 for what the alert says).

## Questions for the owner

- **Who knows the mailbox address?** R06-001 and R06-003 need it; if it was ever used to write to anyone, or the forum staff can see it, treat R06-001 as a launch blocker. A fresh address used only for the subscriptions buys time, not safety.
- **Is the reader a dedicated account and number, or the owner's personal Telegram?** A ban (R06-004/R06-005) then costs the owner their own account, not only the feed. Is there a spare session or a second account ready to switch to?
- **How much RAM does the VPS have?** It decides whether R06-008 is an OOM loop or only a spike.
- **Should edits and deletions follow a card (R06-012)?** Product call.
- **What does a real n8n/Make forum letter's `Authentication-Results` say** (`scripts/mailprobe.py 5 --all`)? The `d=` there is what R06-001's fix pins per forum.

## Noticed outside my scope

- R08: no single-instance lock in `__main__`, and `docs/operations.md:49` suggests `SERVICE=` for a second instance, whose rendered unit reads the same `.env` (same `BOT_TOKEN`, `DB_PATH`, `TG_SESSION`) — see R06-006.
- R05: every letter that passes the forum headers is a stage-1 call, up to `MAIL_BATCH`=50 a minute; there is no per-feed rate cap on what a source may queue, so a hostile mailbox is a provider bill (R06-001).
- R10: `tests/helpers.letter` builds forum letters with no `Authentication-Results` and the tests expect `ok`, so the suite encodes R06-001; fixing it means a Gmail header in the helper. No test covers a slow or huge letter, a chat failing every poll, or a handler exception in `_on_new`.
- R02: the card's «Открыть пост» accepts any `http(s)` URL a source hands over (`delivery/telegram.py:_open_link`); a host allow-list per source family would have limited R06-001 to text.
- R12: `replay.py dump` captures carry chat users' handles and messages (R06-016).
