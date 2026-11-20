# R06 — Sources: Telegram over MTProto, and the mailbox

Scope covered: (in progress) `sources/mail/adapter.py`, `sources/mail/linkedin.py`,
`sources/mail/store.py`, `sources/telegram/adapter.py`, `sources/telegram/store.py`,
`scripts/login.py`, `scripts/mailprobe.py`, `scripts/capture.py`, `docs/sources.md`,
`docs/mail.md`. Not covered: (filled in at the end).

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

## Checked and found sound

## Questions for the owner

## Noticed outside my scope
