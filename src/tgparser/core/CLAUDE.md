# core/

The platform-neutral middle: everything between a source handing over a
`Post` and the bot sending its card. Read
[pipeline.md](../../../docs/pipeline.md) for stage 2 and dedup,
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
  transaction, and it leaves `pending` only with a verdict or its card queued
  in the outbox. A
  failure without a verdict puts it back with a `not_before`, or re-reads and
  lets the claim ledger drop the repeats; it never skips ahead. A loss that
  cannot be avoided is counted in `/stats` and alerted with what was lost.
- A platform's own tables are not declared here: its `store.py` passes them
  to `store.apply_schema`.

## Modules

- `models.py` — `Post`, the one shape every source produces.
- `niches.py` — the catalog of niches and sub-niches: keys, Russian labels
  (the English ones are the bot's, `delivery/texts_en.py`),
  the lines stage 2's prompt lists, and `clean`, which keeps only catalog keys
  of an answer. A niche is added there and nowhere else.
- `users.py` — a user's record and settings, in the payload's own keys and
  codes; the budgets, salaries and countries the screens offer; the steps of
  the setup the funnel counts (`STEPS`); `allows(plan)`, the one place that
  decides what a plan allows, with the plans' prices and `extend`, what a
  payment adds to a plan ([billing.md](../../../docs/billing.md)). A reader
  is a person or a Team group, the same `User` (`group`, `owner` set for a
  group), so the matching never asks which. The settings contract the
  matching reads is its docstring.
- `match.py` — who a post goes to: each user's settings held against its
  facts, with no model asked; the posts that go to nobody whatever the
  settings (`deliverable`); what a card counts as in a user's own numbers.
- `facts.py` — what is read out of every post stage 2 lets through, checked:
  section, niches, the pay in dollars (a fixed table of rates), currency,
  country, a vacancy's company, format and place. Its docstring is the
  payload contract the matching reads.
- `config.py` — settings, providers and model chains, fail-fast validation.
- `store.py` — SQLite: claims, `pending`, orders, deliveries, the outbox and
  the broadcasts it sends, marks, blocks, the sources switched off, users
  and their own numbers, one person erased on request (`forget`), the Team
  groups and their «Беру» (`groups`, `takes`), stats
  (the setup funnel, the cohorts and the speed of the feed with them), the
  journal.
- `pipeline.py` — the sink, batching, dedup, what reaches no chat, publish.
- `llm.py` — stages 1 and 2 and their prompts; the fallback along each chain. Nothing
  is asked of a model about an order after stage 2.
- `bots.py` — how likely a post's author is a bot, out of what the platform
  says of the account and what the journal has of its posts.
- `dedup.py` — text hash, stemmed word overlap, fuzzy match.
- `registry.py` — the `Source` protocol, loading by name, the supervisor and `beat`,
  and the switch `/off` and `/on` turn (`switch`, `is_on`).
- `notify.py` — `deliver`, `alert` and `reposted`, the hooks to the bot;
  `alert` says whether an admin got it, and `Owed`, the one keeper, keeps
  the alerts that reached nobody, a source's or the bot's, until one does.
- `logs.py` — the log line rules and the ring buffer `/logs` reads.
