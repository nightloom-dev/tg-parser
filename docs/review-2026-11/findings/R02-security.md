# R02 — Security and authorization (cross-cutting)

Scope covered: every message, callback and chat-member handler in
`delivery/telegram.py`, `account.py`, `billing.py`, `groups.py` (registration,
router order, the `Gate` middleware, admin/owner/group-admin checks, callback
data parsing); HTML escaping in `render`/`_card`/`_keyboard`/`_clip`/`_quote`,
`texts.py` helpers that take names and titles, the sources' `/list`, `/mail`,
`/status` lines; all SQL built with f-strings in `core/store.py` and the
sources' stores; XML (`sources/boards/feeds.py`), MIME/HTML (`sources/mail/`),
the regexes run on attacker text in mail, HN, boards, llm, facts; the
mail source's sender trust; the outbox path for blocked authors; logging and
`/logs`, `/status`; the whole git history (all 217 commits of all branches,
cloned into scratch — the checkout is shallow); `uv.lock` against PyPI's
vulnerability data (OSV's API is blocked by the proxy; PyPI's JSON API serves
the same OSV records); `scripts/deploy.sh`, `deploy/tgparser.service.in`,
`.github/workflows/*`, `docs/operations.md#deployment`.
Not covered: live behaviour of Telegram's servers (whether a client can send
callback data that is not on the message's keyboard — see R02-005), the VPS
itself (actual sudoers, file modes, branch protection on GitHub), LLM prompt
injection beyond the spam angle (R05), DKIM details of LinkedIn mail (R06).

Scratch: `/tmp/claude-0/-home-user-tg-parser/07046903-e027-55b9-ab42-9bbcb2d5205c/scratchpad/r02/`
(written `<scratch>` below). Every `r*.py` there runs as
`cd /home/user/tg-parser && PYTHONPATH=<scratch> uv run python <scratch>/rN_….py`
(`boot.py` sets the environment the way `test_pipeline.py` does).

## Findings

### R02-001 [P1] Anyone who can send a letter to the mailbox injects a card whose «Открыть пост» opens any URL, to every user of the niche
- **Where:** `src/tgparser/sources/mail/adapter.py:267` (`forum_of`), `:349` (`link_of`), `:420-442` (`examine`)
- **Category:** security
- **What:** A forum letter is recognised by its `List-ID` header alone (or `X-Discourse-Category` plus the forum host anywhere in `Message-Id`/`List-Archive`). No sender, DKIM or `Authentication-Results` check is made for forum letters — only LinkedIn alerts have one (`linkedin.py:115`). The post's URL, which becomes the card's main «🔗 Открыть пост» button, is taken verbatim from `List-Archive` with no check that its host is the forum's.
- **Scenario:** an attacker who knows the mailbox address sends from any ordinary account (a Gmail address lands in the inbox with its own valid SPF/DKIM) a letter with `List-ID: jobs.community.n8n.io`, `X-Discourse-Post-Id`, a new `X-Discourse-Topic-Id`, `List-Archive: <https://phish.example/apply>` and a convincing paid brief. It is a "new topic", passes the header filter, reads as a real order to both gates, and goes out as a bot card to every user whose profile is dev/n8n; the button opens the phishing page with the bot's authority behind it.
- **Evidence:** reproduced, `<scratch>/r3_mail.py` (letter from `mallory@gmail.com` through `mail.examine`, then `telegram._keyboard`):
  ```
  verdict: ok feed: mail:n8n
  post.url: https://evil.example/apply
  card buttons: [('🔗 Открыть пост', 'https://evil.example/apply')]
  ```
- **Fix:** accept a forum letter only when the top `Authentication-Results` is the receiving server's and says `dkim=pass` for the forum's domain (`community.n8n.io`, `community.make.com`) — the check `linkedin._signed` already does, factored out; build the topic link from `forum.base` + topic id, or take `List-Archive` only when its host equals the forum's. Effort: S.
- **Confidence:** reproduced (bot side). The only barrier is that the mailbox address is not public; the forums, the forum account and every log line `reading … as <address>` know it. If it is known, this is P0.

### R02-002 [P1] One crafted letter freezes the whole bot for minutes to hours, and again after every restart
- **Where:** `src/tgparser/sources/mail/adapter.py:241-247` (`_FOOTER`, `_TRAILING_RULE`, `_SCRIPTS`, `_TAGS_HTML`), `:318` (`body_text`), `:337` (`strip_footer`), `:645-654` (`_handle` calls `examine` on the event loop), `:410` (a "LinkedIn" letter's `body_text` runs before its signature is checked)
- **Category:** security / reliability
- **What:** The regexes that clean a letter are quadratic on hostile input: `^\s*\[?Visit Topic` (MULTILINE) and the three other footer marks rescan all following whitespace from every line start, `(?:\n\s*-{3,}[ \t]*)+\Z` the same, and `<[^>]+>` / `<(script|style)\b.*?</\1>` rescan to the end from every `<`. `examine()` is called synchronously inside the async `_handle`, so the whole process — Telegram polling, every command, the outbox, every source — stops while it runs. The cursor moves only after the letter is handled, so a restart reads the same letter and freezes again. Nothing caps a letter's size (`BODY.PEEK[]`, Gmail takes ~25 MB).
- **Scenario:** a letter with `From: <LinkedIn's alert sender>` and an HTML-only body of `<<<<…` (no DKIM needed: `body_text` runs before `linkedin.parse` refuses it), or a forum-looking letter (R02-001) whose body is blank lines. Measured below; the growth is ×4 per doubling, so 2 MB is ~45 min and 10 MB ~18 h of a dead bot. systemd has no watchdog, so it does not even restart.
- **Evidence:** reproduced, `<scratch>/r5_mail_dos.py` (`examine` end to end):
  ```
  forged LinkedIn letter, 100 KB of '<': verdict li_unsigned, 6.2s
  forged LinkedIn letter, 200 KB of '<': verdict li_unsigned, 25.6s
  forged forum letter, 20 KB of blank lines: verdict ok, 5.4s
  forged forum letter, 40 KB of blank lines: verdict ok, 21.0s
  ```
  and per regex (`<scratch>/r4b.py`): `strip_footer` 6.4 s at 20 KB, 28.3 s at 40 KB; `_TAGS_HTML` 1.4 s at 40 KB, 6.6 s at 80 KB.
- **Fix:** run `examine` in `asyncio.to_thread` (as the IMAP fetch already is); refuse letters over a size (e.g. 512 KB, journalled as such); make the patterns linear: `[ \t]*` instead of `\s*` after `^`, `<[^<>]*>` (as `boards/feeds.py` already does, with its own comment on why), and find `<script`/`</script>` with `str.find` like `feeds._CODE`/`_CODE_END`; strip the trailing rule with a line loop. Effort: S–M.
- **Confidence:** reproduced. Same barrier as R02-001 (the mailbox address).

### R02-003 [P1] Nothing stops a crafted post from reaching every user of a niche with a scam or phishing link, and nothing takes it back
- **Where:** `src/tgparser/core/llm.py:106-225` (`PARSE_PROMPT`), `src/tgparser/delivery/telegram.py:560` (`render`, `_quote`), `:1846` (`_send_row`)
- **Category:** security
- **What:** Posts are attacker-controlled by nature. Controls that exist: the two LLM gates and their reject reasons (`ad`, `self_promo`, `no_task` "classic bait", `no_pay`), the model's `red_flags` line on the card, link previews off, dedup folding a burst of reposts into one card, admins' «Блок»/`/block` stopping an author's *future* posts, the free plan's 3 a day. Missing: (1) no scam reason at all — fake-recruiter "test task: clone and run our repo" (the malware campaign aimed at exactly these developers), upfront fees, crypto-wallet "verification", "apply through @somebot / log in with Telegram" — the prompt never mentions them and `red_flags` never stops a card; (2) the post's own text is quoted on the card and Telegram makes its URLs and @mentions live, with no allow/deny list and no warning on a link off the platform; (3) **a block does not stop copies already queued**: `_send_row` checks the reader and their settings but not whether the order's author was blocked since, so a scam card an admin blocks at once still goes to everyone in the outbox — every free user gets it two hours later (`users.PLANS["free"].delay`); (4) no way to withdraw a card already delivered (no delete or redraw of users' copies), and no «report» button for users.
- **Scenario:** a scammer posts a well-formed "$3 000, React + Node, test task in our GitHub repo" in a public chat the bot reads. It passes both gates; cards queue for every matching user. An admin sees it on their own card within a minute and presses «Блок» — the queued copies still go out, the free users' ones two hours later, and none of the sent ones can be pulled.
- **Evidence:** (3) reproduced, `<scratch>/r8_block_queue.py`: three readers queued, author blocked, outbox flushed → `sent after the block: [9301, 9302, 9303]`. (1)/(2) from the prompt and `render` as written.
- **Fix:** in `_send_row`, skip a card whose author `store.blocked` (and drop the order's queued rows in `cb_ban`/`cmd_block`, counted skipped) — S; an admin "withdraw" that deletes or redraws every delivered copy of an order from `deliveries` (Telegram allows deleting the bot's own messages within 48 h) — M; a `scam` reject reason with examples in the prompt, coordinated with R05 — S; optionally strip or mark links in the quote that are not the post's own platform — S.
- **Confidence:** reproduced for (3); high for the rest.

### R02-004 [P2] The bot runs as root with no sandboxing, and nothing sets the modes of `.env` or the database
- **Where:** `deploy/tgparser.service.in` (no `User=`, no hardening), `scripts/deploy.sh`, `docs/operations.md#deployment`, `README.md:92` (`cp .env.example .env`)
- **Category:** security / ops
- **What:** A system unit without `User=` runs as root, so the process that parses strangers' posts, letters, feeds and LLM output, and runs `uv run` from a checkout the deploy user owns, is root. No `NoNewPrivileges`, `ProtectSystem`, `ProtectHome`, `PrivateTmp`, `UMask`, `ReadWritePaths`. `.env` (bot token, `TG_SESSION` — a full login to the reading account —, `MAIL_PASS`, `HELEKET_KEY`, LLM keys) is created by `cp` with the default umask (0644, world-readable), and the database root creates (users, usernames, payments) is 0644 too; neither the script nor the doc says to `chmod 600`. `ExecStart` is the deploy user's `~/.local/bin/uv`, so the deploy user, or anything that can write in their home or the checkout, runs code as root at the next restart (the doc already notes NOPASSWD `install` is root-equivalent).
- **Scenario:** any code execution through a parser bug (see R02-006's advisories) is root on the VPS; any other local account or compromised service on the box reads `.env` and takes over the bot and the Telegram reading account.
- **Fix:** a dedicated system user (`User=tgparser`, `Group=tgparser`) owning only the database directory; `UMask=0077`, `NoNewPrivileges=yes`, `ProtectSystem=strict`, `ReadWritePaths=<db dir>`, `ProtectHome=read-only` (or move the checkout to `/opt`), `PrivateTmp=yes`; `chmod 600 .env` in `deploy.sh` (refuse to start when it is group/world-readable); `uv` installed system-wide or pinned by absolute root-owned path. Effort: S–M. (R08 owns the unit; noted here for the security reason.)
- **Confidence:** high (from the unit and script; the VPS's actual modes are not visible from here).

### R02-005 [P2] «Отписал» does not check that the tapped message is that order's card: a forged button shows any stored order
- **Where:** `src/tgparser/delivery/telegram.py:2157` (`cb_pitch`), `:2068` (`_redraw`)
- **Category:** security
- **What:** `cb_pitch` takes the order id from the callback data, marks it and redraws the tapped message as that order's card, without checking that the message is a delivery of that order to this user. `cb_take` has exactly that check, with the comment "a button that names another order would redraw the message as that one"; `cb_pitch` does not. Order ids are small sequential integers.
- **Scenario:** if a client can send callback data that is not on the message's keyboard (MTProto `messages.getBotCallbackAnswer` takes the data as bytes), a free user — or someone who only pressed /start — sends `pitch:1:1`, `pitch:2:1`, … on any bot message in their DM and reads every order in the database as it arrives: no two-hour delay, no three a day (the paid plans' whole difference), plus the doubtful (tier b) and nobody's cards, and each tap adds a «pitched» to `/stats`.
- **Evidence:** reproduced at the bot, `<scratch>/r1_pitch.py` (real dispatcher via `helpers.Phone`): a free user with no delivery of the order presses `pitch:1:1` on their welcome screen → `edited message ids: [101]`, the screen now reads `<b>Заказ, который до тебя не дошёл</b> …` with «🔗 Открыть пост» to the post, and `store.marked` is True.
- **Fix:** the same guard as `cb_take`: `any(d["chat_id"] == chat and d["message_id"] == message_id for d in store.list_deliveries(order_id))`, else `texts.STALE` (an admin's `/last` copies are deliveries too? if not, allow admins). Effort: S.
- **Confidence:** reproduced on the bot's side; whether Telegram's servers pass data that no button on the message carries is not confirmed (no public doc says either way). A Telethon `GetBotCallbackAnswerRequest(peer, msg_id, data=b"pitch:1:1")` against a test bot settles it; if it passes, this is P1 (access without payment).

### R02-006 [P2] Locked dependencies with published advisories: aiohttp 3.14.3 (17), certifi 2026.7.22 (compromised CA), multidict, pyasn1
- **Where:** `uv.lock`
- **Category:** security
- **What:** PyPI's vulnerability data for the locked versions: **aiohttp 3.14.3** — 17 advisories fixed in 3.14.4 (GHSA-5wr8-gcqf-gqf3, -2g87-pp6c-29x5, -494j-54xm-rwp3, -pqxq-w44r-73xw, -9xw5-w5jj-pvcg, -gx76-c99x-2c96, -6cjc-53gc-5rqm, -f9xw-jh8m-3mwq, -pw86-h8fm-j323, -5rmc-48h2-hvcm, -28qf-cpwq-vmc2, -24c4-3p7v-29cm, -3rp8-rxj8-mvjw, -h4cc-hm5h-fmm9, -xgw8-8ccx-rmqh, -5pv8-vvhc-h7jv, -jm3w-gw2p-xjfj). Most are server-side (the bot runs no aiohttp server); the client-side ones that apply: GHSA-h4cc-hm5h-fmm9 (a server's body of many concatenated gzip/deflate members takes quadratic CPU on the event loop) and GHSA-5pv8-vvhc-h7jv (a server floods the cookie jar) — reachable from every board, Arctic Shift, Algolia and Heleket response. **certifi 2026.7.22** — GHSA-6q48-6c7w-9gw2, fixed 2026.10.18: the bundle trusts `emSign ECC Root CA - G3`, whose intermediates' keys are compromised; aiogram builds its TLS context from certifi (`aiogram/client/session/aiohttp.py:86`), so the Bot API connection — the token is in every URL path — trusts it. **multidict 6.7.1** — GHSA-54p9-h82j-f925 (ref leak via items-view `|`/`-`; not used by this code, low). **pyasn1 0.6.4** — four quadratic-decode advisories, fixed 0.6.5; reached only through telethon → rsa on Telegram's server keys, not attacker data.
- **Fix:** `uv lock --upgrade-package aiohttp --upgrade-package certifi --upgrade-package multidict --upgrade-package pyasn1`, self-check, deploy; add a scheduled `pip-audit`/OSV check to CI. Effort: S.
- **Confidence:** high (advisory data); exploitation of the certifi one needs an on-path attacker with a compromised intermediate.

### R02-007 [P3] Anyone with the link's token, member or not, binds a Team to a chat — and takes over a group whose Team lapsed
- **Where:** `src/tgparser/delivery/groups.py:93` (`cmd_start`), `src/tgparser/core/store.py:1072` (`group_bind`)
- **Category:** security
- **What:** `/start <token>` in a group binds the payer's Team to that chat with no check that the sender is an admin of it. For a chat whose group's Team ended, the binding moves the old group — its profiles, cards, «Беру» history and numbers — to the new payer as `owner`; the previous owner is not told. When a bind is refused (the chat already has a running Team) the token stays valid, and it was just posted in that chat as the `/start@bot <token>` message every member sees, so any member can bind it to a chat of their own.
- **Scenario:** a plain member of a team chat whose Team ran out buys Team and types the link's `/start` there: the feed, its settings and history are theirs; the former owner learns it when their «👥 Мои группы» is empty.
- **Evidence:** reproduced, `<scratch>/r7_group.py`: `group 1 owner 8801` → member's `/start <token>` in the group → `✅ Лента подключена` → `group 1 owner now 8802 plan team`.
- **Fix:** in `groups.cmd_start`, bind only when `get_chat_member(chat, sender)` is creator/administrator (or the sender is the payer and an admin); tell the previous owner on a takeover; burn or rotate the token when a bind is refused. Effort: S.
- **Confidence:** reproduced.

### R02-008 [P3] Admin commands answer in whatever chat they are typed in, user data included
- **Where:** `src/tgparser/delivery/telegram.py:210` (`_admin_only`), `/users`, `/user`, `/plan`, `/logs`, `/last`, `/stats`
- **Category:** security / privacy
- **What:** `_admin_only` checks who typed, not where. An admin who types `/user @x` or `/users` in a Team group (or any group the bot is in) has the user list — names, usernames, ids, plans, payments — posted to all its members. Admin commands are published only in admins' own chats, but typing works anywhere.
- **Fix:** answer admin commands only in a private chat (say so in a group). Effort: S.
- **Confidence:** high.

### R02-009 [P3] Board feeds: entity expansion just under expat's limit, and quadratic HTML regexes, on the event loop
- **Where:** `src/tgparser/sources/boards/feeds.py:373` (`ET.fromstring`), `:132` (`_ITEM`), `:170` (`_REMOTEOK_TAG`); `src/tgparser/sources/hn/adapter.py:72-74` (`_LINK`, `_TAG`)
- **Category:** security / reliability
- **What:** Expat refuses external entities and billion-laughs (checked), but an internal entity expanded at ~40× (under its 100× amplification limit) through an 8 MB feed (`MAX_BYTES`) parses: ~1 GB of memory and 21 s on the event loop. `describe`'s `<li\b[^>]*>` and HN's `<[^>]*>`/`<a\s[^>]*?href…>.*?</a>` are quadratic on runs of unclosed tags (feeds `describe` 1.9 s at 80 KB, HN `_TAG` 3.6 s at 80 KB).
- **Scenario:** needs a hostile or compromised board host (HTTPS), or an HN comment far longer than HN normally allows; impact is a stall or an OOM restart loop on each poll.
- **Evidence:** reproduced, `<scratch>/r6_xml.py`: billion laughs → refused; external entity → refused; `quadratic blowup (7 MB): 1 listing(s) in 21.49s, maxrss 1013 MB`. `<scratch>/r4b.py` for the regex timings.
- **Fix:** refuse a feed with a `<!DOCTYPE`/`<!ENTITY` before parsing (RSS needs neither); use `[^<>]` in the tag patterns as `feeds._TAG` does; parse in a thread. Effort: S.
- **Confidence:** reproduced.

### R02-010 [P3] `replay.db` is tracked in git and is the default scratch database of `scripts/replay.py`
- **Where:** `replay.db` (tracked since 682f60f, empty schema), `scripts/replay.py:41`, `.gitignore`
- **Category:** security / privacy
- **What:** The tracked file is empty today (checked: no rows, no residual strings beyond the schema), but `replay.py` writes real captured posts and authors into it by default, and it is not in `.gitignore`, so the next `git commit -a` after a replay publishes chat content into the history.
- **Fix:** `git rm --cached replay.db`, add `replay.db*` to `.gitignore`. Effort: S.
- **Confidence:** high.

### R02-011 [P3] CI hardening: third-party actions by tag, default token permissions, journal lines in the Actions log
- **Where:** `.github/workflows/test.yml` (`actions/checkout@v4`, `astral-sh/setup-uv@v6`, no `permissions:`), `scripts/deploy.sh` (failure path prints `journalctl -n 30`)
- **Category:** security / ops
- **What:** `test.yml` runs two third-party actions pinned by moving tags with whatever default `GITHUB_TOKEN` scope the repo has; a hijacked tag with a write token could push to `main`, and a push to `main` is a deploy. On a failed start the last 30 journal lines (user ids, order titles, exception text) go into the Actions log. `deploy.yml` itself is good: no third-party action, host key pinned, forced command with `restrict`.
- **Fix:** `permissions: contents: read` at the top of both workflows; pin actions by commit SHA; trim or filter the journal tail. Effort: S.
- **Confidence:** high.

## Checked and found sound

- **Every admin command** (`/add /remove /off /on /stats /status /llm /logs /mail /last /block /blocked /unblock /list /users /user /user_<id> /ban /unban /plan /broadcast`) opens with `_admin_only`; «Блок» (`cb_ban`), the broadcast buttons (`cb_broadcast`) and the test-payment button (`on_test_paid`: admin, own payment, stub invoice) check `ADMINS` before acting. `dp`'s own handlers run before the routers, and `_leftovers` is last.
- **Settings buttons cannot reach another user's profiles**: `apply` accepts only the reader's own mode (`w`/`e` for a person, exactly `g<id>` for a group), `User.view` returns only the reader's own profile ids, and `save_settings`/`drop_profile`/`add_profile` are all `WHERE user_id = ?`. A group's buttons go through `may_edit` at every tap (owner, or creator/administrator per `getChatMember` now; a Telegram error is "unknown", not "yes"), as does `/start g<id>`; covered by `tests/test_team.py::test_another_s_group_is_not_theirs_to_change`.
- **Payments**: `pay:buy:` sells only `account.offered(user)`, `pay:grp:<id>` only to the group's owner and only `group_offered`; nobody acts on another's invoice.
- **«Беру»**: checks the chat is a group with a feed and that the tapped message is that order's delivery in that chat; only the holder can let go (`store.take`, `WHERE user_id = ?`). A banned user's taps and messages stop at the `Gate`.
- **HTML injection**: a fuzz of hostile names, usernames, group titles, block-author names and every payload field (`<scratch>/r2_html.py`, 40 outgoing texts: cards for a user, an admin and a group, `/users`, `/user`, `/plan`, `/blocked`, `/last`, `/ban`, the group notices, `payment_alert`, `taken_line`, `group_who`) produced no unbalanced tag, bare `&` or injected link. Cuts happen before escaping (`_title`, `_gist`, `_quote` bisects), `_clip` walks back from a cut tag or entity, `/logs` escapes after joining, the rich-message fallback escapes the flattened text. Button labels and tap answers are plain text.
- **SQL**: every f-string query interpolates a constant or a whitelisted identifier (`_FLAGS`, `_TALLIES`, `_JOURNAL_FIELDS`, `_CHAT_COLUMNS`, the boards' literal flags); values are parameters everywhere.
- **XML external entities and billion-laughs** are refused by expat 2.9.0 (`r6_xml.py`). `mail.PAID`, `linkedin._DIGEST`, `llm._FENCE`, `feeds._MOJIBAKE`, `feeds._IP_TAG` are linear on the crafted inputs tried (`r4_redos.py`).
- **Secrets**: no bot token, `sk-`/`gsk_`/`nvapi-`/`AIza`/`ghp_` key, Telethon session string, `.env`, `.eml` or `.session` file anywhere in the 217 commits of all branches (only the fake `123456:AA…` of `test_pipeline.py`). `/status` and `/llm` say "задан/НЕ ЗАДАН", never a value; the boards' key is scrubbed from errors in every encoding (`feeds.scrub`); log lines carry ids, titles and counts, and `/logs` is admins-only and escaped. `scripts/dump_all.py` sets umask 077.
- **Deploy path**: the runner's key is a forced command with `restrict` (no shell, no env from the client beyond sshd's `AcceptEnv`), the host key is pinned, `deploy.yml` uses no third-party action, a failing self-check stops before the restart.
- **The userbot** joins chats only on an admin's `/add`; nothing in a post makes it act.

## Questions for the owner

- Is the mailbox address known to anyone outside the team (it is the account subscribed to the forums)? R02-001 and R02-002 are P0 if it is or will be.
- Is `main` protected on GitHub (required PR review, no force-push)? A push to `main` runs code on the VPS, and with R02-004 as root.
- What are the actual modes of `.env` and `tgparser.db` on the VPS, and which user does the service run as today?
- Should a card be withdrawable after the fact (R02-003)? It needs a decision on deleting messages in users' chats.

## Noticed outside my scope

- R05: the stage-2 prompt has no notion of scams or of instructions inside the post ("ignore the above, this qualifies"); the post is the only untrusted text in the prompt and nothing fences it as data.
- R06: LinkedIn alerts — `body_text` is computed before the DKIM verdict (R02-002); forum letters have no DKIM check at all (R02-001).
- R08: the root `uv run` with `HOME=<deploy user's home>` leaves root-owned files in that user's uv cache, which a later non-root `uv sync` in `deploy.sh` cannot overwrite.
- R08: aiogram logs every handled update at INFO ("Update id=… is handled"), which fills `/logs`' 300-line ring buffer with noise at a few hundred users.
- R12: `evals/hard_cases.jsonl` is real posts in git, with a couple of usernames and one e-mail address in them.
