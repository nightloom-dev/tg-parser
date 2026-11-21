# delivery/

`telegram.py` is the bot and the only output: every card, command answer,
alert, recap and broadcast goes out through it, and the owner's commands —
`/users`, `/user`, `/ban`, `/unban`, `/forget`, `/plan`, `/invoice`, `/refund`, `/broadcast` — are at its end. `account.py` is the users' side of it —
`/start` and the setup, `/settings`, `/me`, `/pause`, `/resume`, `/stop`, the gate
that turns a banned user away, the old subscribers' invitation — on a router
`telegram.py` includes, and imports nothing of `telegram.py`; `billing.py` is
`/tariff`'s buttons, the invoice — in Telegram Stars, or in crypto — the
Stars Telegram asks about, takes and gives back, and the loop that settles
payments and ends plans ([billing.md](../../../docs/billing.md)), on a router
of its own;
`groups.py` is a Team group's chat — bound by a payment's link, the bot
removed, muted or moved there, `/settings` in a group — on a router of its
own; `texts.py` is every word a user reads; `outbox.py` sends whatever is owed to users out of
the `outbox` table, at Telegram's pace (`SEND_RATE`); `heartbeat.py` requests
`HEARTBEAT_URL` while the bot is well, for a monitor outside the box
([operations.md](../../../docs/operations.md#watched-from-outside)). The core reaches the bot only through the hooks in
`core/notify.py` (`deliver`, `alert`), which `__main__._wire`
fills in; nothing in `core/` imports this package. Commands,
buttons, `/status` and the logs are in [bot.md](../../../docs/bot.md),
`/stats` and the recap in [stats.md](../../../docs/stats.md), and what a card
says in [pipeline.md](../../../docs/pipeline.md) (tiers, vacancies).

## Before editing

- **Everything the bot says to a user is in Russian and in English**, to an
  admin in Russian: cards, buttons, command answers, the command menu's
  descriptions; alerts and the recap are the admins'. Code, comments and log
  lines stay in English. What a user reads — the setup and settings screens,
  their buttons and answers, `/help`, the menu — is written in `texts.py`
  (Russian) and `texts_en.py` (English, the same names) and nowhere else, so
  it can be read and reworded together; a new text goes into both, and
  `tests/test_lang.py` fails on one that did not. Niches and countries are
  named from their catalogs in Russian and from `texts_en.NICHE_NAMES`,
  `MARKET_NAMES` in English.
- **No long dash in anything the bot says**, to a user or an admin, in
  either language: a plain hyphen, «заказ - твой». `render` writes stage 2's
  dashes the same way (`_hyphens`); the post's own words are quoted as
  posted. `tests/test_ux.py` (`NEVER`) and `tests/test_lang.py` fail on one,
  and `test_no_alert_says_a_long_dash` on one in any Russian text built in
  `src/`, the alerts of `core/` and the adapters among them.
- **A text is in its reader's language** ([bot.md](../../../docs/bot.md#languages-russian-and-english)).
  Callers read `texts.NAME` and name no language: the dispatcher's middleware
  sets it for whoever made the update. Anything written for somebody else — a
  card, a notice queued by a loop — is drawn inside `texts.use(reader.lang)`.
  Never `from .texts import NAME`, and never a text kept at import: either
  fixes the language it was read in.
- **Rich messages fall back to plain text.** `/status`, `/llm`, `/list`,
  `/blocked`, `/mail`, `/help` and every `/stats` message go through
  `_send_rich` (`sendRichMessage`); when Telegram refuses one, the same lines
  go out as escaped, paged plain text. A new rich message uses it too, and its
  numbers have to survive the fallback.
- **Admin or anyone.** An admin command opens with `_admin_only(m)`, which
  tells a non-admin so instead of staying silent, and answers an admin only
  in their DM, never in a group; admins are `ADMIN_IDS`. The
  menu and `/help` are built from `PUBLIC_COMMANDS` and `ADMIN_COMMANDS`, and
  admin commands are published only to each admin's own chat, never to a
  group. A new command goes into one of the two and into the Commands table
  in bot.md, with who may use it.
- **Cards go to the users who get cards** (`store.active_users`: set up, not
  paused, stopped, banned or unreachable) and whose settings the post matches
  (`core/match.py`), and to the Team groups the bot may write in
  (`store.active_groups`), matched the same way — decided in `_readers` and
  nowhere else; how soon and how many a day is the plan's, in `_queue`. A
  reader is a person or a group (`store.reader`, by the chat id's sign);
  nothing past `_card` and `_post_to` asks which.
- **Nothing is sent to many users but through the outbox.** `deliver` queues
  (`store.outbox_add`, then `_poke`); `outbox.Sender` sends, drawing a card
  for its reader when its turn comes (`_send_row`). Anything else for many
  users is a batch of body rows at `store.OUTBOX_BULK` — `/broadcast`'s is
  `store.broadcast_send`, which queues and marks it sent in one transaction,
  and `_settled` reports it once the outbox has none of it left; the old
  subscribers' invitation is `store.invite_queue`, the same way. Never a
  loop of `_send` over users: it knows neither Telegram's limits nor a
  restart. **Alerts, the recap and a broadcast's report go to the admins
  only,** and a failed alert is logged whole rather than raised: `alert`
  says whether an admin got it, for a source that keeps what it owes. A user who
  blocked the bot is marked unreachable and counted, never alerted.
- **A settings button carries what it offers too** (`u:<w|e|g<group>>:<verb>:<args>`),
  under 64 bytes, and nothing about a walk lives in memory: every screen is
  drawn from the store, so a tap after a restart works. Every tap is answered,
  but one `account.pace` holds from a person tapping faster than anybody could.
  A new handler for buttons goes before `_leftovers`, the catch-all router.
- **A plan is never checked by name**: `users.allows(user.plan)` says what it
  allows.
- **`DRY_RUN`:** cards, card edits, the recap, alerts, a broadcast and the
  old subscribers' invitation go to the log instead of Telegram; commands and
  the settings screens still answer.
- **A card is its reader's:** `render` draws it in one place, `_card` for one
  viewer — their own «Отписал» (`store.marks`), and on an admin's card «Блок»
  and what only admins see; a group's chat sees «Беру» and who took it
  (`store.taken`) instead. A tap redraws the tapped copy, and a block the
  admins' copies; nothing edits every copy of a card, and a repost edits none.
- **A card button carries what it offers** (`pitch:<id>:1` or `:0`,
  `ban:<id>:1` or `:0`, `take:<id>:1` or `:0`), not a toggle, so a tap on a stale copy only brings
  that copy up to date.
- **Nothing secret in a message:** `/status` says whether a secret is set,
  never its value.
