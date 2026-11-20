# R04 — Bot and the Telegram Bot API

Scope covered: (in progress) `delivery/telegram.py`, `delivery/outbox.py`,
`delivery/groups.py`, `delivery/account.py`, `core/notify.py`, `__main__.py`
(how polling and the outbox are wired and stopped), aiogram 3.30's
`start_polling`. Not covered: (filled in at the end).

## Findings

### R04-001 [P1] A deploy aborts the cards in the air: `start_polling` closes the bot's HTTP session while the outbox is still in its STOP_GRACE
- **Where:** `src/tgparser/__main__.py:122` (`main` → `until_stopped`), `src/tgparser/delivery/outbox.py:189` (`Sender._land`)
- **Category:** reliability
- **What:** `until_stopped` cancels every job at once on SIGTERM. The polling job is
  `dp.start_polling(bot, handle_signals=False)` with aiogram's default
  `close_bot_session=True`, whose `finally` runs `bot.session.close()` at once.
  The outbox shares that `Bot` and its aiohttp session; closing it aborts every
  request in the air, so `_land()` has nothing to wait for: each in-flight card
  fails with `TelegramNetworkError`, is written back with `tries=1`, and the next
  start sends it again — though Telegram had already taken it. The graceful stop
  the review added ("A deploy otherwise sent every card in the air a second
  time") does not work in the real wiring; its test runs the sender without
  `start_polling`.
- **Scenario:** a push to `main` (every push is a deploy) while cards are going
  out → every card in the air (up to `2 × SEND_RATE` = 50, typically a handful)
  arrives twice for its reader. The same for anything else in the air on that
  session (billing's sends, an alert).
- **Evidence:** repro `r04/stop_dup.py` (scratch dir): a fake Bot API server on
  localhost takes each `sendMessage` and answers 0.5 s later; 20 readers owed a
  card; SIGTERM after the 5th send; `until_stopped(dp.start_polling(...), sender.run())`
  exactly as `main` does.
  ```
  close_bot_session = True
  Telegram took 5 sendMessage, answered 0 before the stop
  written down as delivered: 0
  still owed (sent again by the next start): 20; of them Telegram already took: 5
     940000 tries 1 TelegramNetworkError: HTTP Client says - ServerDisconnectedError: Server disconnected
  close_bot_session = False
  Telegram took 5 sendMessage, answered 5 before the stop
  written down as delivered: 5
  still owed (sent again by the next start): 15; of them Telegram already took: 0
  ```
- **Fix:** `dp.start_polling(bot, handle_signals=False, close_bot_session=False)`
  and close `bot.session` in `main` after `until_stopped` returns; stop polling
  with `await dp.stop_polling()` rather than `task.cancel()` (see R04-002); add
  the real `start_polling` (with a fake session) to
  `test_sigterm_stops_the_bot_once_the_cards_in_the_air_landed`. Effort: S.
- **Confidence:** reproduced
- **Decision:** "Review: a stop is graceful" (decisions.md) — this is the bug that defeats it.

### R04-002 [P2] After SIGTERM aiogram keeps polling: updates are fetched and confirmed during the shutdown, and their handlers are cut off
- **Where:** `src/tgparser/__main__.py:66-79` (`until_stopped.stop` cancels the `start_polling` task)
- **Category:** reliability
- **What:** cancelling the task that runs `dp.start_polling` interrupts its
  `asyncio.wait`, but the inner `_polling` task aiogram created is never
  cancelled (aiogram only cancels it on its own stop signal,
  `dp.stop_polling()`). It keeps calling `getUpdates` — each call confirms the
  batch before it — for the whole shutdown (the outbox's STOP_GRACE, up to
  10 s), and the handler tasks it starts are cancelled when `asyncio.run`
  ends. (After the session is closed, aiogram's `AiohttpSession` simply opens
  a new one.)
- **Scenario:** a deploy while users tap: a tap or command fetched in those
  seconds is confirmed to Telegram and dropped half-handled — no answer, the
  button spins; an `on_tap` change is saved but not redrawn. Every deploy.
- **Evidence:** repro `r04/stop_poll.py`: fake Bot API whose `getUpdates`
  answers one new `/support` every 0.2 s; SIGTERM at 1.0 s; a second job takes
  3 s to stop, as the outbox's grace does.
  ```
  close_bot_session = True | SIGTERM at ~1.0 s; jobs cancelled at [1.01]
  getUpdates answered after the stop: 9 [(2.21, '105', 106), (2.42, '107', 107), ...]
  close_bot_session = False | SIGTERM at ~1.0 s; jobs cancelled at [1.01]
  getUpdates answered after the stop: 14 [(1.26, '106', 106), (1.46, '107', 107), ...]
  ```
  (offset = the update id before it: each call confirms the previous update.)
- **Fix:** in `stop()`, `await dp.stop_polling()` (or set it off with
  `asyncio.create_task`) before cancelling the other jobs, so polling ends
  cleanly and confirms nothing more; optionally give in-flight handler tasks
  a second. Effort: S.
- **Confidence:** reproduced

## Checked and found sound

## Questions for the owner

## Noticed outside my scope
