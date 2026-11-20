# R03 — Pipeline and data integrity

Scope covered: (in progress — being written as I go). Not covered: (in progress).

Scratch scripts: `/tmp/claude-0/-home-user-tg-parser/07046903-e027-55b9-ab42-9bbcb2d5205c/scratchpad/r03/`
(run as `cd /home/user/tg-parser && PYTHONPATH=. uv run python <scratch>/<name>.py`).

## Findings

### R03-001 [P1] A card whose write-down fails after Telegram took it is sent again — every second, without end, while the database refuses writes
- **Where:** `src/tgparser/delivery/telegram.py:1893-1900` (`_send_row`: `_post_to` then `store.record_delivery`), `src/tgparser/delivery/outbox.py:210-249` (`Sender._one`)
- **Category:** reliability
- **What:** `_send_row` sends the card and only then writes `deliveries` and deletes the outbox row (`record_delivery`). If that write raises, `_one` treats it as a failed *send*: the generic `except Exception` schedules a retry (`outbox_retry`) and the card goes out again. If the retry's own write also fails (the database refuses every write: disk full, `SQLITE_IOERR`, a lock held past `busy_timeout`), the exception escapes `_one`, the row is left exactly as it was (`tries` 0, due now), and the next page read sends it again as soon as `PER_CHAT` (1 s) allows — to every reader of every queued card, at the full `SEND_RATE`, until writes succeed again. Even when only `record_delivery` fails once, the reader gets a second copy 5 s later.
- **Scenario:** the VPS disk fills (logs, a WAL held open by a long read, a backup copy). Reads still work, so every queued card is drawn and sent; nothing can be written down. 500 readers × each queued card × one copy a second — the bot spams every user and risks Telegram's spam limits on the bot account. Same, at a lower rate, with an admin's `sqlite3 tgparser.db` left in a write transaction.
- **Evidence:** reproduced.
  - `r03/outbox_resend.py` — on-disk DB, a second connection takes the write lock right after Telegram accepted the first send (busy_timeout shortened to 0.3 s to run fast): `messages Telegram took for one card to one user: 8` in 4 s; `unretrieved task errors: 7 {'database is locked'}`.
  - `r03/outbox_full.py` — every outbox write raises `database or disk is full` for one fake minute: `one card, 10 readers ...: 601 messages; per reader min 60 max 61`.
- **Fix:** separate "Telegram took it" from "it was written down". In `_send_row`, wrap the post-send bookkeeping: on a DB error after a successful send, keep the message id in memory (e.g. `Sender.sent_unrecorded[row_id] = message_id`), never re-send a row in that set, and retry only the write; or write a "sending" mark (`tries`/`not_before` far in the future) *before* the send in its own transaction, so a failure after it can never make the row due again — a lost write then means at most "not counted", never "sent again". Also stop the sender (and alert) after N consecutive write failures instead of looping. Effort: M.
- **Confidence:** reproduced (the mechanism); the trigger is rare but the blast radius is every user.

### R03-002 [P1] The fuzzy dedup folds distinct orders and vacancies from different clients into one card: the second never reaches anyone
- **Where:** `src/tgparser/core/dedup.py:24-34` (`normalize`), `:79-119` (`match`); `src/tgparser/core/pipeline.py:342-347` (`_publish`)
- **Category:** correctness
- **What:** the fuzzy pass compares stage 2's *retelling* (title + stack + description, cut at 400 chars) — not the post — at 0.72 for two different clients. Stage 2 writes that retelling in a fixed shape ("2-3 sentences: what to do and what to hand over", in Russian whatever the post's language), and the fields that tell two orders apart are not in it: the budget, the client, the company of a vacancy, the contact. Two different clients asking for the same kind of work the same day therefore read as one repost; the later one is folded (`dupes`), its link appended to a card that already went out and is never edited, and nobody is sent it.
- **Scenario:** within `DEDUP_WINDOW` (24 h): @kate wants a logo for a coffee shop, @ivan a logo for a bakery; Acme and Initech both hire a "Senior Python Developer"; two clients want a Tilda landing page. Each second order is folded into the first.
- **Evidence:** reproduced, `r03/dedup_fp.py` and `r03/dedup_fp2.py` (distinct clients, retellings in stage 2's shape, `dedup.match` against the real store):
  ```
  FOLDED (2, 'fuzzy', 0.896) | Логотип для пекарни        (first: Логотип для кофейни, @kate vs @ivan)
  FOLDED (5, 'fuzzy', 0.822) | Дизайн карточек для Ozon    (first: ... для Wildberries)
  FOLDED (4, 'fuzzy', 0.872) | Frontend-разработчик React  (company Альфа vs Бета)
  FOLDED (7, 'fuzzy', 0.789) | Senior Python Developer     (Acme Inc vs Initech)
  FOLDED (6, 'fuzzy', 0.885) | Логотип и фирменный стиль   (кофейня vs стоматология)
  FOLDED (5, 'fuzzy', 0.807) | UI/UX дизайн мобильного приложения (food delivery vs fitness tracker)
  kept   overlap=0.50 | Лендинг на Tilda для фитнес-клуба (differently worded retelling)
  ```
  9 of 9 template-shaped pairs and 4 of 7 freely reworded pairs folded. `tests/test_dedup.py` checks that an *unrelated* order is kept, never a same-kind order from another client.
- **Fix:** fuzzy-fold only when there is positive evidence of the same lead: the same client key (`orders.client`), or the same contact/URL in the post, or the same company for a vacancy; between different known clients require a much higher bar on the *post's own text* (`orders.text`, already stored) rather than the retelling, or don't fold at all. Never fuzzy-fold two vacancies whose `company` differs. Keep the hash pass. Add a check with same-kind orders from different clients. Effort: S–M.
- **Confidence:** reproduced (on retellings I wrote in the prompt's shape; confirm on production with `SELECT ... FROM journal WHERE outcome='dup' AND json_extract(dup,'$.how')='fuzzy'` and compare the two posts' texts).
- **Decision:** M1 (`decisions.md:111`) only fixes which tiers fold into which; nothing chose cross-client folding.

## Checked and found sound

## Questions for the owner

## Noticed outside my scope
