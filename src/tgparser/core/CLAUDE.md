# core/

The platform-neutral middle: everything between a source handing over a
`Post` and the bot sending its card. Read
[pipeline.md](../../../docs/pipeline.md) for stage 2 and dedup,
[scoring.md](../../../docs/scoring.md) for stage 3 and the draft,
[llm.md](../../../docs/llm.md) for the models and
[the journal](../../../docs/operations.md#the-journal); the root
[CLAUDE.md](../../../CLAUDE.md) maps each module to its doc.

## Before editing

- **Nothing here imports a platform:** no `telethon`, `aiogram` or `aiohttp`,
  no `from ..sources` or `from ..delivery` — `test_core_never_imports_a_platform`
  checks every module. `openai` is the provider client, not a platform. The
  bot is reached through the hooks in `notify.py`, which `__main__._wire`
  fills in, and nothing here names a source.
- **No post is lost silently.** `pipeline.sink` is the one way in:
  `store.admit` claims the post in `seen` and queues it in `pending` in one
  transaction, and it leaves `pending` only with a verdict or its card sent. A
  failure without a verdict puts it back with a `not_before`, or re-reads and
  lets the claim ledger drop the repeats; it never skips ahead. A loss that
  cannot be avoided is counted in `/stats` and alerted with what was lost.
- A platform's own tables are not declared here: its `store.py` passes them
  to `store.apply_schema`.

## Modules

- `models.py` — `Post`, the one shape every source produces.
- `config.py` — settings, providers and model chains, fail-fast validation.
- `store.py` — SQLite: claims, `pending`, orders, deliveries, blocks, stats, the journal.
- `pipeline.py` — the sink, batching, dedup, score and draft, what reaches no chat, publish.
- `llm.py` — stages 1 to 3, the vacancy check, the drafter and their prompts; the fallback along each chain.
- `dedup.py` — text hash, stemmed word overlap, fuzzy match.
- `profile.py` — reads `profile/team.md` and `portfolio.md` for the score and the draft.
- `registry.py` — the `Source` protocol, loading by name, the supervisor and `beat`.
- `notify.py` — `deliver`, `refresh` and `alert`, the hooks to the bot.
- `logs.py` — the log line rules and the ring buffer `/logs` reads.
