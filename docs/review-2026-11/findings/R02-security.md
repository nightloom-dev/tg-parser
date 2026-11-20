# R02 — Security and authorization (cross-cutting)

Scope covered: (in progress — being written as I go). Not covered: (in progress).

## Findings

### R02-001 [P1] Anyone who can send a letter to the mailbox injects a card whose «Открыть пост» opens any URL, to every user of the niche
- **Where:** `src/tgparser/sources/mail/adapter.py:267` (`forum_of`), `:349` (`link_of`), `:420-442` (`examine`)
- **Category:** security
- **What:** A forum letter is recognised by its `List-ID` header alone (or `X-Discourse-Category` plus a host string in `Message-Id`/`List-Archive`); no sender, DKIM or `Authentication-Results` check is made for forum letters (only LinkedIn alerts have one, `linkedin.py:115`). The post's URL — the card's main «🔗 Открыть пост» button — is taken verbatim from the `List-Archive` header with no check that its host is the forum's.
- **Scenario:** an attacker who knows the mailbox address sends, from any ordinary account (e.g. a Gmail address, so it lands in the inbox with valid SPF/DKIM of its own), a letter with `List-ID: jobs.community.n8n.io`, `X-Discourse-Post-Id: 1`, `X-Discourse-Topic-Id: <new>`, `List-Archive: <https://phish.example/apply>` and a convincing paid brief. It is a new topic, passes the header filter, reads as a real order to both LLM gates, and is delivered as a bot card to every user whose profile is dev/n8n — the button opens the phishing page, with the bot's authority behind it. Nothing in the pipeline looks at the URL.
- **Evidence:** reproduced, `<scratch>/r02/r3_mail.py` (crafted letter from `mallory@gmail.com` through `mail.examine`, then `telegram._keyboard`):
  ```
  verdict: ok feed: mail:n8n
  post.url: https://evil.example/apply
  card buttons: [('🔗 Открыть пост', 'https://evil.example/apply')]
  ```
- **Fix:** (1) accept a forum letter only when the top `Authentication-Results` is the receiving server's and has `dkim=pass` for the forum's domain (`community.n8n.io`, `community.make.com`) — the same check `linkedin._signed` already does; (2) build the topic URL from `forum.base` + topic id, or accept `List-Archive` only when its host equals `urlsplit(forum.base).netloc`. Effort: S.
- **Confidence:** reproduced (the bot side). The barrier is only that the mailbox address is not public; the forums know it, and it is the account the owner signed up to the forums with.

(more findings follow below as they are written)

## Checked and found sound

## Questions for the owner

## Noticed outside my scope
