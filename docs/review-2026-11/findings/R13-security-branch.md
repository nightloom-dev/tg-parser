# R13 — Security of what the branch adds or changes

Scope covered: (in progress) `sources/mail/auth.py`, the forum rule in
`sources/mail/adapter.py`.

Scratch: `/tmp/claude-0/-home-user-tg-parser/07046903-e027-55b9-ab42-9bbcb2d5205c/scratchpad/r13/`
(written `<scratch>` below). Every `r*.py` there runs as
`cd /home/user/tg-parser && PYTHONPATH=<scratch> uv run python <scratch>/rN_….py`
(`boot.py` sets the environment the way `test_pipeline.py` does).

## Findings

### R13-001 [P1] An RFC 2047 encoded word in Gmail's Authentication-Results is decoded before it is parsed: a sender's DKIM identity or selector adds a `dkim=pass` for n8n, Make or LinkedIn
- **Where:** `src/tgparser/sources/mail/auth.py:95` (`signers`: `str(found[0])`), reached from `adapter._vouched` (forum letters) and `linkedin.signed` (LinkedIn alerts)
- **Category:** security
- **What:** The letter is parsed with `email.policy.default`, and `str()` of an unstructured header decodes every `=?charset?q?…?=` in it — Python 3.13 does so even in the middle of a word. `_results` then parses the *decoded* text, so a `;`, a quote or a bracket the sender encoded is a real one to it. The careful comment/quote handling of the fix for R02-001 never sees the sender's words as they were. Gmail's dkim results echo text the signer chooses even for a signature that does not verify: the selector (`header.s=`) and the identity (`header.i=`, whose domain may be any made-up subdomain of `d=`). A `q`-encoded word uses only `=`, `?`, `_`, letters, digits and dots, all of which are legal there.
- **Scenario:** an attacker sends the mailbox a forum-looking letter (List-ID `jobs.community.n8n.io`, a new `X-Discourse-Topic-Id`, a paid brief with their own link in the text) with a DKIM-Signature of their own domain whose `i=` is `@=?us-ascii?q?x_header.s=3Dz=3B_dkim=3Dpass_header.d=3Dcommunity.n8n.io_header.b=3D?=.evil.example` (no key needed: the signature may fail). Gmail writes `dkim=neutral (no key for signature) header.i=@=?…?=.evil.example …`; the bot reads `…header.s=z; dkim=pass header.d=community.n8n.io …` and believes the letter. It goes out as an n8n card to every matching user, its text (with the attacker's links, live in Telegram) quoted, and its topic id claimed for good. The same with `linkedin.com` passes `linkedin.signed`, and the letter's jobs become vacancy cards.
- **Evidence:** reproduced at the parser, `<scratch>/r1b_ar_ew.py` (whole letter through `adapter.examine`) and `<scratch>/r1c_ar_ew.py`:
  ```
  decoded top A-R: mx.google.com; dkim=neutral (no key for signature) header.i=x header.s=z; dkim=pass header.d=community.n8n.io header.b=@evil.example …
  signers: ['community.n8n.io']
  examine: ok mail:n8n
    post: mail:n8n 999999 https://community.n8n.io/t/999999 | Paid: build an n8n HubSpot sync, $2000 /  / We pay $2000 … https://evil.exam…
  i= domain label  linkedin.com      signers=['linkedin.com'] linkedin.signed=True
  s= selector      community.n8n.io  signers=['community.n8n.io'] linkedin.signed=False
  ```
  The card's button is now the forum's own link (that fix holds); the text is not.
- **Fix:** read the raw header, never a decoded one: take `msg.get_all(...)` from a `policy=email.policy.compat32` parse of the header block (it returns the undecoded text), or simply refuse a top Authentication-Results containing `=?` (Gmail never writes one of its own); add the three payloads above to `tests/test_mail.py`. Effort: S.
- **Confidence:** reproduced on the bot's side. Not confirmed: that Gmail echoes a selector or an identity holding `=?…?=` verbatim (it echoes both for signatures that fail, and the characters are legal in them; no test account was used). One letter to a test Gmail inbox settles it. Same barrier as R02-001: the mailbox address must be known.

## Checked and found sound

## Questions for the owner

## Noticed outside my scope
