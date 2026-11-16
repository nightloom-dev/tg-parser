# tg-parser

Order-hunting aggregator. Several platforms are read in parallel, a two-stage
LLM pipeline picks out real client orders, and a Telegram bot delivers each one
to a group topic and to team members' DMs.

Four sources share the full pipeline — Telegram chats over MTProto,
subreddits off Reddit's own Atom feed, the monthly Hacker News hiring threads
off Algolia's search API, and a mailbox: the n8n and Make community job boards
and LinkedIn job alerts, read out of the letters rather than off the sites. The
chats and subreddits are managed from the bot with `/add` and `/remove`; the HN
threads find themselves every month; the mailbox reads whatever the account is
subscribed to. They share everything downstream of the read:
one normalised post, one classifier, one strict gate, one dedup ledger, one feed.

Stage 1 is tuned for recall on IT orders and lets almost anything development-\
shaped through, staff vacancies in IT included. Stage 2 is the strict gate: a
clean order goes to the group feed and to DMs, a doubtful one goes to DMs only,
a staff vacancy goes to a topic of its own — the team offers that employer a
contractor instead of a hire; one hired in Russia or Belarus goes to DMs
only — and anything it rejects as not work we take
(self-promo, ads, digests, bait, non-dev roles, a staff vacancy that is only a
title, as LinkedIn's alerts list them) is counted in `/stats` but never
delivered.

Every order that survives all of that and turns out to be new gets a score
from 1 to 5 on how well it fits the team, read against the team's own
[profile](docs/scoring.md#order-scoring), and only a 4 or a 5 makes a card. A 5 is a scope, a
budget from $100, a post under a day old, our stack and nothing the team never
takes; a 4 is ours with one of those missing, most often the budget. A
card that goes out carries a drafted first message to the client, one
button-tap away. A staff vacancy is checked instead of scored: remote, our
stack, open to Ukraine and Czechia, or no card. The message itself is
kept whole, one tap away from the card too. Whoever writes to the client
presses [«Отписал»](docs/bot.md#отписал-written-to-the-client) on the card, and `/stats`
counts per feed how many orders the team actually went for. A card that is a
bot's gets [«Блок»](docs/bot.md#блок-authors-whose-posts-are-not-read) from an admin, and
nothing its author posts on that platform is read again.

In the mailbox, the headers settle which letters are new forum topics and a
DKIM check which are real LinkedIn alerts; each topic, and each role in an
alert, then goes through the same stages as a message from a chat. See
[forum job boards](docs/mail.md#forum-job-boards-by-mail) and
[LinkedIn job alerts](docs/mail.md#linkedin-job-alerts-by-mail).

## Layout

Three layers, and the dependencies only point inwards: sources and delivery
both know about the core, the core knows about neither. Paths below are under
`src/tgparser/`.

| File | Role |
|---|---|
| `core/models.py` | `Post` — the one shape every source produces |
| `core/config.py` | neutral settings, the LLM providers and model chains, fail-fast validation |
| `core/store.py` | SQLite schema, the claim ledger, orders, stats, the [journal](docs/operations.md#the-journal) |
| `core/llm.py` | stage 1 batch classifier, stage 2 parser, stage 3 score and vacancy check, reply drafter; the fallback along each model chain |
| `core/profile.py` | reads the team profile and portfolio the score is judged against |
| `core/dedup.py` | fingerprint, word overlap, fuzzy match |
| `core/pipeline.py` | the sink, batching, dedup, scoring and drafting, what reaches no chat, publish |
| `core/registry.py` | the `Source` protocol, loading by name, the supervisor |
| `core/notify.py` | the three hooks the core reaches the outside world through |
| `core/logs.py` | the log line rules and the ring buffer `/logs` reads |
| `delivery/telegram.py` | the bot: commands, rendering, delivery, recap |
| `sources/*/store.py` | each platform's own tables — chat list, subreddits, cursors, ledgers — on the core's connection |
| `sources/telegram/` | MTProto reader: live events + history polling |
| `sources/reddit/` | subreddits, read off Reddit's `new.rss`; `rss.py` is the client and the Atom parser |
| `sources/hn/` | Hacker News hiring threads, read off `hn.algolia.com`; `api.py` is the client, `threads.py` the list |
| `sources/mail/` | forum job boards: IMAP reader, header filter, into the queue |
| `sources/mail/linkedin.py` | LinkedIn job alerts in the same mailbox: signature check, letter → a post per role ([docs/mail.md](docs/mail.md#linkedin-job-alerts-by-mail)) |
| `__main__.py` | validation, wiring, one supervised task per source |
| `scripts/login.py` | mint `TG_SESSION`, once, on your own machine |
| `scripts/replay.py` | `dump` a Telegram chat's messages to a capture; `run` a capture through the real pipeline — always into `replay.db` (or `REPLAY_DB`) with `DRY_RUN` on, so the production `.env` is safe to source |
| `scripts/deploy.sh`, `deploy/tgparser.service.in` | the deploy on the VPS and the systemd unit it renders — see [deployment](docs/operations.md#deployment) (repo root) |
| `scripts/mailprobe.py` | dump real forum and LinkedIn letters, read-only, to check the filter; `-o` writes them as `replay.py` input, `--save` as `.eml` |
| `scripts/hnprobe.py` | dump real HN threads, read-only, as `replay.py` input |
| `scripts/dump_all.py` | on the VPS: every chat's last days, each message with what the pipeline did with it, plus the journal, `orders` and the counters — for testing the prompts; read-only on the database |
| `scripts/eval.py` | how many real orders the two gates let through, on a labelled set: per stage, per model, per run — see [testing the gates](docs/operations.md#testing-the-gates) |
| `scripts/capture.py` | the capture format `replay.py`, `eval.py` and `dump_all.py` share |
| `evals/` | labelled sets for `eval.py`; `hard_cases.jsonl` is the edge cases the gates are most likely to get wrong (repo root) |
| `scripts/llmprobe.py` | try every model the chains name: listed, JSON mode, latency, rate-limit headers, `--burst` for the real limit |
| `profile/` | `team.md` and `portfolio.md`: who we are, for the score (repo root) |
| `docs/` | one document per area, listed in the [docs index](#docs-index), and the design plans behind the bigger features, with the numbers they were decided on (repo root) |
| `.github/workflows/` | `test.yml` runs the self-check on every push, `deploy.yml` deploys every push to `main` (repo root) |
| `test_pipeline.py`, `tests/` | self-check, no framework: `test_pipeline.py` is the runner, the checks live in `tests/test_<area>.py` and the shared fakes in `tests/helpers.py` (repo root) |

## Setup

Python 3.13 or newer and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
cp .env.example .env    # SOURCES, bot token, admin ids, LLM key, per-source keys
uv run python scripts/login.py   # mint TG_SESSION, run locally once
```

Then:

```bash
set -a && . ./.env && set +a && uv run python -m src.tgparser
```

`SOURCES` decides what is read — `telegram` alone by default. Each source
validates its own environment at startup, so a deployment that reads only
Reddit never has to invent a `TG_SESSION`. Always required: `BOT_TOKEN`,
`ADMIN_IDS` and a key for every provider the model chains name.
`.env.example` is the full list of settings, each with a comment; the
[docs](#docs-index) cover the ones whose behaviour needs more than a line.

Shadow mode (`DRY_RUN`), the model settings and the upgrade from the
Telegram-only version are in
[docs/operations.md](docs/operations.md#setup-details-beyond-the-basics).

## Docs index

How each part works, and why, is in one document per area under `docs/`. Read
the one for the part you touch rather than all of them; paths are under
`src/tgparser/` unless they are at the repo root.

| Doc | What it covers | Read it before touching |
|---|---|---|
| [sources.md](docs/sources.md) | the `Source` protocol and the `Post` a source hands over, the sink and the supervisor; Telegram's reading modes and why it stores an `access_hash` | a new platform, `core/registry.py`, `core/models.py`, `sources/telegram/` |
| [reddit.md](docs/reddit.md) | the Atom-feed reader: its settings, the `/add` check and the shared request slot, the mark and paging, the hourly sweep, the job subreddits' narrow feed, throttling and loss alerts | `sources/reddit/` |
| [hn.md](docs/hn.md) | the monthly hiring threads off Algolia: which threads, finding them each month, reading their comments, retries, replaying real threads with `hnprobe.py` | `sources/hn/`, `scripts/hnprobe.py` |
| [mail.md](docs/mail.md) | the read-only mailbox: forum topics picked by their headers, LinkedIn alerts checked by DKIM and read by the line, roles, the cursor, alerts, `mailprobe.py` | `sources/mail/`, `scripts/mailprobe.py` |
| [bot.md](docs/bot.md) | every command and card button, the command menu, `/status`, `/llm`, `/logs` and the log line rules, `/mail`, `/last`, «Отписал» and «Блок» | `delivery/telegram.py`, `core/notify.py`, `core/logs.py` |
| [stats.md](docs/stats.md) | the `stats` counters per feed, per platform and per model, the shapes of `/stats`, the daily recap, how long counters and orders are kept | a counter, `/stats` or the recap |
| [pipeline.md](docs/pipeline.md) | stage 2's strict gate: the reject reasons, `dev_evidence`, tiers A, B and V, `DROP_REASONS`, title-only vacancies, vacancies in Russia and Belarus; the three dedup passes | `core/pipeline.py`, `core/dedup.py`, the stage prompts in `core/llm.py` |
| [scoring.md](docs/scoring.md) | stage 3: the 1–5 score against `profile/`, `SCORE_MIN`, the facts that hold the number, the vacancy check, the signed source-text link; the drafted reply and its template | the score, the vacancy check or the draft in `core/llm.py`, `core/profile.py`, `profile/` |
| [llm.md](docs/llm.md) | providers and `MODEL_*` chains, going around a failing model, the race for the score and the draft, the reserve and what it costs; what happens when every model is down | the calls in `core/llm.py`, the providers in `core/config.py`, `scripts/llmprobe.py` |
| [operations.md](docs/operations.md) | `DRY_RUN`, the model settings and the upgrade note; deploying, by hand and on every push to `main`; the journal; `scripts/eval.py`; the self-check | `scripts/deploy.sh`, `deploy/`, `.github/`, the journal, `scripts/eval.py`, `scripts/dump_all.py`, the tests |

## Design history

The `docs/*-plan.md` files are the plans the bigger features were built from,
written in Russian, with the measurements and the decisions behind them. They
describe how those features were decided, not how they work now, and may not
match current behaviour: where a plan and an area doc disagree, the area doc
is right.

- [hn-orders-plan.md](docs/hn-orders-plan.md) — Hacker News as a source of orders.
- [linkedin-alerts-plan.md](docs/linkedin-alerts-plan.md) — LinkedIn job alerts, read through the mailbox.
- [multi-provider-plan.md](docs/multi-provider-plan.md) — free providers in front, a paid OpenRouter model in reserve.
- [order-scoring-plan.md](docs/order-scoring-plan.md) — stage 3, scoring an order 1 to 5 against the team profile.
