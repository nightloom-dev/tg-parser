# R04 — Bot and the Telegram Bot API

Scope covered: `delivery/telegram.py` (sends, edits, taps, the card
keyboard, the outbox hooks, recap, command menu, admin commands,
`/broadcast`), `delivery/outbox.py`, `delivery/groups.py`,
`delivery/account.py`, `core/notify.py`, `__main__.py` (how polling and the
outbox are wired and stopped), aiogram 3.30's `start_polling` and error
mapping; `docs/bot.md`, `docs/stats.md` against them. Repros are in the
scratch dir `r04/`, run against the fakes in `tests/helpers.py` and a fake
Bot API server on localhost. Not covered: `telegram.py`'s `/status`, `/llm`,
`/blocked` and `/stats` rendering (read lightly); `texts.py` read in part;
`billing.py` only where the bot's taps meet it (R01's); nothing checked
against a real phone or the real Bot API (flood control, migrated messages).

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
  `test_sigterm_stops_the_bot_once_the_cards_in_the_air_landed`. Until then
  `docs/bot.md:300` ("so a deploy sends nothing twice") is not true. Effort: S.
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

### R04-003 [P3] A group admin's two quick taps on the group's settings: the first is lost
- **Where:** `src/tgparser/delivery/account.py:997-1031` (`_on_group_tap`)
- **Category:** correctness
- **What:** `_on_group_tap` reads the group (`store.group(group_id)`), then
  awaits `may_edit` — a `getChatMember` round trip for anyone but the owner —
  and only then `apply`s the tap to the group *as read before the await*.
  `apply` saves the whole profile (`store.save_settings`), so of two taps
  whose awaits overlap, the second overwrites the first. The person's own
  `on_tap` has no await before `apply` ("No await in here") and is safe; the
  owner's path returns from `may_edit` without suspending and is safe too.
- **Scenario:** a team lead who is an admin (not the payer) ticks two
  sub-niches of the group's profile in quick succession → only the last one
  is kept; the redrawn screen shows one tick, and they tap again. The same
  for any pair of filter taps.
- **Evidence:** repro `r04/group_race.py` (getChatMember answered in 0.2 s,
  two `u:g1.3:sub:design:<sub>:1` taps fed at once):
  ```
  group 1 profile 3 subs before: {'design': '*'}
  taps: ['u:g1.3:sub:design:uiux:1', 'u:g1.3:sub:design:brand:1']
  subs after two taps: {'design': ['brand']} (both were tapped on)
  ```
- **Fix:** re-read the group after `may_edit` returns (`group = store.group(group_id)`
  just before `apply`), keeping `apply` free of awaits. Effort: S.
- **Confidence:** reproduced

### R04-004 [P3] Two taps on a plan's term while the provider is slow open two invoices, and the tap is answered only after the provider
- **Where:** `src/tgparser/delivery/billing.py:180-207` (`open_invoice`), `:333-352` (`on_buy`, `on_team`)
- **Category:** ux
- **What:** the "a second tap shows the same one again" guard
  (`store.payment_waiting`) only finds an invoice whose provider id is written
  (`invoice IS NOT NULL`), which happens after `await _create(row)`. Two taps
  whose `_create` overlap each open a payment row and a Heleket invoice. And
  the tap is answered (`answer_tap`) only after Heleket answers (up to the
  30 s timeout), so the button spins meanwhile — which is what invites the
  second tap; past Telegram's callback window the answer is refused as "query
  is too old" (caught and logged).
- **Scenario:** Heleket takes a few seconds; the user taps «1 месяц» twice →
  two open invoices for the same plan, two provider calls every 30 s until
  each is paid or cancelled; the screen shows whichever edit landed last. No
  money is lost (a second payment extends the plan), but it is a confusing
  first payment.
- **Evidence:** repro `r04/double_buy.py` (provider patched to answer in 1 s,
  two callback updates fed at once):
  ```
  button: pay:buy:plus:1
  provider asked for 2 invoice(s); open payments: [{'id': 1, ..., 'status': 'open', 'invoice': 'uuid-1'},
   {'id': 2, ..., 'status': 'open', 'invoice': 'uuid-2'}]
  ```
- **Fix:** answer the tap first (`answer_tap(q)` before `open_invoice`), and
  let `payment_waiting` find an open row with no invoice yet (made in the last
  minute) and show «счёт готовится» instead of asking again. Effort: S.
- **Confidence:** reproduced

### R04-005 [P3] Flood waits outside the outbox: `_send` and `_send_rich` sleep out any 429 inline and without bound, and a burst into an admin's DM can hold every reader's cards
- **Where:** `src/tgparser/delivery/telegram.py:1626-1632` (`_send`), `:1656-1658` (`_send_rich`), `:1680` (`alert`), `:2249` (`_redraw_author`); `src/tgparser/delivery/outbox.py:218-230`
- **Category:** reliability
- **What:** two parts.
  1. `_send` and `_send_rich` answer a `TelegramRetryAfter` by sleeping
     `retry_after + 1` and calling themselves again, with no cap on the wait
     or the number of rounds. `alert` loops over the admins through `_send`,
     and the core and sources await `notify.alert` inline: `core/llm.py:341,
     360, 429, 463, 483`, `sources/mail`, `sources/hn`, `sources/boards`,
     `core/registry.py:297`. Only Reddit bounds it (`ALERT_TIMEOUT`,
     `sources/reddit/adapter.py:936`). A long flood wait on an admin's chat
     stalls the LLM stage or the source loop that raised the alert for that
     long, once per admin.
  2. The outbox takes a 429 in any DM as the whole bot's ("retry after holds
     every send", decision M4). The sends that are not paced by the outbox
     all land in admins' DMs: alerts, `/last` (up to 10 cards at once),
     `send_recap`, and `_redraw_author`, which after a «Блок» edits every
     admin's copy of every card of that author back to back. If one of those
     earns a 429 and the outbox's next card to that admin meets it too, no
     reader gets a card for `retry_after` seconds.
- **Scenario:** an admin blocks a spam author with 60 cards on disk → about
  120 edits in a row across the admins' DMs → Telegram answers 429 for a
  while. A card for that admin is due in the same seconds, so every card to
  every reader waits. Separately: an alert from the LLM fallback during a
  flood wait holds the batch of posts behind it.
- **Evidence:** read from the code; not reproduced (needs Telegram's real flood
  control). The outbox's global hold is tested
  (`test_retry_after_holds_every_send`); nothing bounds the inline waits.
- **Fix:** cap the wait in `_send`/`_send_rich` (e.g. give up past 60 s, log it)
  and turn the recursion into a loop; send `alert` as a fire-and-forget
  task, or wrap it in a timeout in `notify`, the way Reddit does. In the
  outbox, hold only the chat when the 429 comes from a DM that just took an
  unpaced burst, or pace `_redraw_author`'s edits (one a second per chat).
  Effort: S.
- **Confidence:** plausible
- **Decision:** M4 "'retry after' holds every send". Reported for the
  interaction with the unpaced admin sends, not for the rule itself.

### R04-006 [P3] `/user` for a user with several full profiles is past 4096 characters, and the command answers nothing
- **Where:** `src/tgparser/delivery/telegram.py:3522-3532` (`cmd_user`), `src/tgparser/delivery/texts.py:1459` (`user_html`)
- **Category:** ux
- **What:** `user_html` prints every profile's settings in full, the numbers
  per window and every group the user owns, and `cmd_user` sends it with one
  `m.answer`. Pro and Team allow 5 profiles (`core/users.py:307-308`). Past
  4096 characters Telegram refuses the message ("message is too long"), the
  `TelegramBadRequest` goes to aiogram's error log, and the admin sees
  nothing. The other admin lists (`/users`, `/users quiet`, `/users top`) are
  capped; this one is not.
- **Scenario:** the owner looks up a Pro user who set up four or five
  detailed profiles (or a Team owner with groups) → `/user 123` is silent.
- **Evidence:** `r04/userhtml.py`, `r04/userhtml_n.py`, `r04/userplain.py`: a
  profile with every niche and sub ticked, every country and currency
  excluded, top thresholds, and every number filled:
  ```
  profiles/groups 1 0 -> 1669   3 1 -> 3266   4 0 -> 3727   5 0 -> 4411
  5 profiles + 5 groups: html 5438, visible chars 5262, utf16 units 5362
  ```
  (`/me` stays under 800.)
- **Fix:** send it through `_pages`, a message per profile past the first
  page, or as a rich message with the plain-text fallback that already
  pages. Effort: S.
- **Confidence:** reproduced

### R04-007 [P3] Admin commands answer in any chat, groups included: `/last` posts admin cards into a Team group, and `/users`, `/user` list people there
- **Where:** `src/tgparser/delivery/telegram.py:210` (`_admin_only` checks who, not where), `:3105-3125` (`cmd_last` draws `_card(..., m.from_user.id)` into `m.chat.id`), `:3483`, `:3522`, `:3062`, `:2716`
- **Category:** security
- **What:** `_admin_only` checks only that the sender is an admin. In a group,
  `/last` sends the admin's view of each card (stage 2's reasons on a
  doubtful card, «Блок», «Отписал») with the admin's buttons, and `/users`,
  `/user`, `/logs` and `/stats` answer with users' names, plans and numbers.
  The menu hides them in groups (`_publish_commands`), but typing them works.
  An admin is often also a member of the team's group, or of a test group.
- **Scenario:** the owner, inside a client team's group, types `/user 123` or
  `/users top` out of habit → the group reads other customers' names,
  `@usernames`, plans and activity.
- **Evidence:** read from the code. `_admin_only` (`is_admin(m)`) has no
  chat-type check; `cmd_last` uses `m.chat.id` as the destination.
- **Fix:** let `_admin_only` refuse outside a private chat ("в личке"), or
  register the admin commands with `F.chat.type == "private"`. Effort: S.
- **Confidence:** high

### R04-008 [P3] The recap is claimed before it is sent: one network error, 5xx or 404 on the morning send loses that day's recap
- **Where:** `src/tgparser/delivery/telegram.py:2141-2142` (`recap_loop`), `:2124-2127` (`send_recap`), `:1659` (`_send_rich`)
- **Category:** reliability
- **What:** `store.claim_recap(yesterday)` marks the day sent, then
  `send_recap` sends four rich messages per admin. `_send_rich` falls back to
  plain text only on `TelegramBadRequest` and `TelegramForbiddenError`; a
  `TelegramNetworkError`, a `TelegramServerError` (5xx) or a
  `TelegramNotFound` (404, which is what an older Bot API server answers for
  an unknown method like `sendRichMessage`) raises out of `send_recap`, is
  logged as "recap failed", and the day is never tried again. The same
  missing fallback leaves `/help`, `/status` and `/stats` silent on such an
  error.
- **Scenario:** Telegram has a minute of 502s at the recap hour → the admins
  get no numbers that day, or only the first admin gets part of them.
- **Evidence:** read from the code; aiogram 3.30 maps 404 to
  `TelegramNotFound` (`aiogram/client/session/base.py:122`), which is not a
  `TelegramBadRequest`.
- **Fix:** catch `TelegramAPIError` (minus RetryAfter) for the fallback in
  `_send_rich`, and either claim the day after the send or retry
  `send_recap` a few times on a network or server error before giving up.
  Effort: S.
- **Confidence:** high
- **Decision:** "claimed atomically per day" (stats.md): kept; only the
  failure after the claim is the problem.

### R04-009 [P3] «Беру» on a Team group's cards from before the group became a supergroup answers «устарело»
- **Where:** `src/tgparser/delivery/telegram.py:2207-2221` (`cb_take`), `src/tgparser/core/store.py:1156-1170` (`group_migrate`)
- **Category:** ux
- **What:** when a basic group is upgraded (an admin turns on topics, makes
  it public, or the group passes 200 members), `group_migrate` moves the
  group, its outbox, `deliveries` and `takes` to the new chat id. The cards
  already sent stay messages of the old chat in Telegram (the old history
  is shown above the new one), so a tap on their «Беру» carries the old
  chat id: `store.group_at(old)` is `None` → `STALE`. If Telegram reports the
  tap under the new id instead, the message id in `deliveries` no longer
  matches it → `STALE` again.
- **Scenario:** a team turns on topics in its group in the middle of a week
  → none of the open orders sent before can be taken, and the old cards'
  "taken by" never changes.
- **Evidence:** read from the code; which chat id Telegram gives a tap on a
  migrated message was not checked against the real API.
- **Fix:** keep the old chat id on the group (`migrated_from`) and let
  `store.group_at` and `cb_take`'s delivery check accept it. Effort: S.
- **Confidence:** plausible

### R04-010 [P3] The group command menu is in the default language only
- **Where:** `src/tgparser/delivery/telegram.py:2413-2416` (`_publish_commands`), `src/tgparser/delivery/texts_en.py:1172`
- **Category:** ux
- **What:** the menu of every group is published once, at startup, with
  `BotCommandScopeAllGroupChats` and `texts.GROUP_COMMANDS` read in the
  default language. A group has a language of its own (`group.lang`, used
  by `groups.py` for its messages), and `texts_en.GROUP_COMMANDS` exists,
  but no group ever gets it.
- **Scenario:** an English-speaking team pays for Team and opens the menu in
  its group → «кто настраивает ленту группы», «что я умею».
- **Evidence:** read from the code: no `language_code` and no
  `BotCommandScopeChat` for a group anywhere.
- **Fix:** publish the English list too with `language_code="en"` on the
  same scope (Telegram picks it by the member's app language), or a
  `BotCommandScopeChat` per group in `group.lang` when it is bound or its
  language changes. Effort: S.
- **Confidence:** high

### R04-011 [P3] A reader who unblocks the bot without writing to it stays unreachable
- **Where:** `src/tgparser/delivery/groups.py:34-36` (`my_chat_member` filtered to groups), `src/tgparser/core/store.py:835-840` (`seen_user`)
- **Category:** ux
- **What:** reachability comes back only through `seen_user`, on a message
  or a tap in the DM. A private `my_chat_member` update ("member" after
  "kicked") is what Telegram sends when a user unblocks the bot, and it is
  already in `allowed_updates` (for the groups), but the only handler is
  filtered to groups, so it is dropped. Unblocking from Telegram's privacy
  settings, rather than with the chat's «Перезапустить» button, sends no
  /start.
- **Scenario:** a user who blocked the bot by mistake unblocks it from the
  blocked-users list and waits for cards → none come until they write.
- **Evidence:** read from the code; `allowed_updates` resolved from the
  dispatcher is `['callback_query', 'message', 'my_chat_member']`
  (`r04/updates.py`).
- **Fix:** a private `my_chat_member` handler: `member` → `set_flag(...,
  "reachable", True)`, `kicked` → `False` (which also stops queueing cards
  for them before the first refused send). Effort: S.
- **Confidence:** high

## Checked and found sound

- **Updates asked for.** `allowed_updates` is resolved from the handlers:
  `callback_query`, `message`, `my_chat_member`. Edited messages, channel
  posts, `chat_member`, reactions and inline queries are never fetched.
  Channels are filtered out (`_GROUP`); free text in a group is ignored;
  forwarded messages go through the same handlers as typed ones and do no
  harm.
- **callback_data under 64 bytes.** The worst case of every button the code
  builds is 46 bytes: `u:g9999999.99999999:sub:design:presentations:0`
  (a seven-digit group id, an eight-digit profile id, the longest niche and
  sub keys) (`r04/cbdata.py`). Card (`pitch:`, `ban:`, `take:` + id),
  broadcast, payment and Team buttons are short. Group ids in callbacks are
  the row id, not the negative chat id.
- **Sizes.** Every settings screen is under 800 characters; every toast and
  `show_alert` is under 200 (`r04/toasts.py`). The card renderer clips at 4096
  by units and never cuts inside a tag (tested in the repo). A strict
  Telegram-HTML check over every screen of `test_ux.walk`, in Russian and in
  English, found no stray `<`, `>`, `&` and no unsupported tag
  (`r04/html_check.py`; the `<h3>` it flags is `/help`'s rich message).
- **Forbidden.** In the outbox and `_send`: the reader is marked unreachable
  once, counted and not alerted, their queued rows are dropped, and
  `active_users`/`audience` leave them out; any message or tap in the DM
  sets them reachable again (`Gate` → `seen_user`), so /start brings them
  back. A group: Forbidden or "chat not found" → `present=0`, the owner is
  told; a muted group is caught by `_MUTED`.
- **Migration.** Both service messages (`migrate_to_chat_id`,
  `migrate_from_chat_id`) and `TelegramMigrateToChat` in `_post_to` move the
  group in one transaction; `outbox_chat` re-reads the moved id. A group's
  429 holds only that group.
- **"Not modified", "message to edit not found", "query is too old".**
  `_show` ignores "not modified" and otherwise sends the screen anew (also for
  an `InaccessibleMessage`); `_redraw` skips a copy it cannot edit;
  `answer_tap` catches the late answer.
- **Double taps.** `on_tap` and `apply` have no `await` before the save, so two
  «Готово» or two filter taps in a DM are serial; `finish_setup` is
  idempotent and the sample is sent once. `cb_take` is `INSERT OR IGNORE` and
  checks that the card tapped is this order's in this group. Every button
  carries the state it offers, so a stale button only redraws its copy. No
  FSM is used: nothing is left behind in memory.
- **Middleware.** aiogram's `UserContextMiddleware` → `_in_their_language`
  (a `ContextVar`, safe across concurrent handler tasks) → `Gate` (outer, on
  `message` and `callback_query`, so it covers every included router). A
  banned user is turned away before any handler.
- **Broadcast.** Admins only, at both the command and the button;
  `broadcast_send` queues and marks sent in one transaction, so a double
  «Отправить» sends once; each reader is re-checked at their turn; the report
  is retried and sent once. The outbox's unique `(order_id, chat_id)` index
  keeps a card from being owed twice.
- **Groups nobody paid for.** The bot added to a group without a payment link
  answers with `GROUP_HOW` after 5 s and posts nothing else; it never reads
  a channel.

## Questions for the owner

- Is privacy mode on for the bot in BotFather? With it on, a bare `/settings`
  in a group that has another bot reaches neither; Team's help text should
  then say `/settings@<bot>`.
- Should the admin commands answer only in a private chat (R04-007)?
- Should the bot leave a group it was added to without a payment, after a
  while, rather than stay in it?
- Is a 429 in one admin's DM meant to hold every reader's cards (M4), given
  the unpaced admin sends (R04-005)?

## Noticed outside my scope

- R01: two quick taps on a term open two Heleket invoices; `payment_waiting`
  only finds a row with its invoice id written (R04-004).
- R08: a second instance (an old process not yet dead) gets
  `TelegramConflictError` on polling while both outboxes send the same rows;
  and the stop sequence in R04-001/R04-002 is the deploy's.
- R11: `handle_as_tasks` runs every update as its own task with no limit and
  no per-user throttle, and `/stats` and `/me`'s `own_numbers` run
  synchronous SQLite work in the event loop; `_readers` loads every user per
  order.
- R12/R02: admin answers posted in a group (R04-007) put other users' data
  in front of a client's team.
- R12/R09: no privacy policy, bot description or `/privacy` command is set
  from code.
