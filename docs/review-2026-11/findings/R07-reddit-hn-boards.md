# R07 — Sources: Reddit (Arctic Shift), Hacker News, job boards

Scope covered: (in progress — being written as the review goes).

## Findings

(in progress)

### R07-0xx [P2] A failed admin alert is never retried, though the sources' code and docs say it is
- **Where:** `src/tgparser/delivery/telegram.py:1680` (`alert`), `src/tgparser/sources/boards/adapter.py:445-452` (`_tell_failing`), `:502-504` (`_check_quiet`), `:473-476` (`_tell_lost`), `src/tgparser/sources/reddit/adapter.py:934-940` (`_tell`), `:915-932` (`_alert_lost`)
- **Category:** reliability
- **What:** `delivery.alert` catches every exception per admin and returns normally, so `notify.alert` never raises. Every source-side "the alert could not be sent, try again" branch is dead code: boards' `unflag(board, "told"/"alerted")`, and Reddit's "alerts that cannot be sent go to the log whole" (only a 60 s timeout reaches it). `_alert_lost` then calls `reddit_store.told()` and deletes the loss rows whether the message arrived or not.
- **Scenario:** Telegram answers 5xx / a network error / `TelegramBadRequest` while a source reports a loss: the board's "lost listings" alert, a refused web3.career key, a quiet board, or Reddit's "these hours are lost" message is gone; the flag says "told", the `reddit_lost` row is deleted, and `delivery.alert` logs only "alert to X failed" without the text.
- **Evidence:** `telegram.py:1689-1693` `for user_id in ADMINS: try: await _send(...) except Exception: log.exception("alert to %s failed", user_id)`, and `_send` itself swallows `TelegramBadRequest`/`Forbidden`. docs/boards.md: "A failed alert — Telegram down — is taken back and sent with the next read." The loss itself is still logged once at `log.error` level when it happens (reddit `adapter.py:711`, boards `adapter.py:464`), so not everything is lost.
- **Fix:** have `alert` return whether at least one admin got it (or raise when none did), and let the sources' existing retry branches use it; log the alert text on failure. Effort: S.
- **Confidence:** high
