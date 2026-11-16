# delivery/

`telegram.py` is the bot and the only output: every card, command answer,
alert and recap goes out through it. The core reaches it only through the
hooks in `core/notify.py` (`deliver`, `refresh`, `alert`), which
`__main__._wire` fills in; nothing in `core/` imports this package. Commands,
buttons, `/status` and the logs are in [bot.md](../../../docs/bot.md),
`/stats` and the recap in [stats.md](../../../docs/stats.md), and what a card
says in [pipeline.md](../../../docs/pipeline.md) (tiers, vacancies) and
[scoring.md](../../../docs/scoring.md) (the source text).

## Before editing

- **Everything the bot says is in Russian:** cards, buttons, command answers,
  alerts, the recap, the command menu's descriptions. Code, comments and log
  lines stay in English.
- **Rich messages fall back to plain text.** `/status`, `/llm`, `/list`,
  `/blocked`, `/mail`, `/help` and every `/stats` message go through
  `_send_rich` (`sendRichMessage`); when Telegram refuses one, the same lines
  go out as escaped, paged plain text. A new rich message uses it too, and its
  numbers have to survive the fallback.
- **Admin or anyone.** An admin command opens with `_admin_only(m)`, which
  tells a non-admin so instead of staying silent; admins are `ADMIN_IDS`. The
  menu and `/help` are built from `PUBLIC_COMMANDS` and `ADMIN_COMMANDS`, and
  admin commands are published only to each admin's own chat, never to a
  group. A new command goes into one of the two and into the Commands table
  in bot.md, with who may use it.
- **Cards go to the DM subscribers** (`store.list_subscribers`); there are no
  group feeds. **Alerts go to the admins only,** and a failed alert is logged
  rather than raised.
- **`DRY_RUN`:** cards, card edits, the recap and alerts go to the log
  instead of Telegram; commands still answer.
- **A card button carries what it offers** (`pitch:<id>:1` or `:0`,
  `ban:<id>:1` or `:0`), not a toggle, so a tap on a stale copy only brings
  that copy up to date.
- **Nothing secret in a message:** `/status` says whether a secret is set,
  never its value, and the `/start text_<id>_<sig>` link is signed with an
  HMAC keyed off `BOT_TOKEN`.
