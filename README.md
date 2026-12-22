# tg-parser

Order-hunting aggregator. Several platforms are read in parallel, a two-stage
LLM pipeline picks out real client orders and vacancies, and a Telegram bot
delivers each one to the DMs of the users who set up their feed with `/start`.

Five sources share the full pipeline — Telegram chats over MTProto,
subreddits through Monid, a paid API, the monthly Hacker News hiring threads
off Algolia's search API, the job boards that publish their listings as a feed
or an API (Remote OK, Hashtag Web3, web3.career, CryptoJobsList, Remotive), and
a mailbox: the n8n and Make community job boards and LinkedIn job alerts, read
out of the letters rather than off the sites. The chats and subreddits are
managed from the bot with `/add` and `/remove`; the HN threads find themselves
every month; the boards are a list in the code; the mailbox reads whatever the
account is subscribed to. They share everything downstream of the read:
one normalised post, one classifier, one strict gate, one dedup ledger, one feed.

The feed is for freelancers and job seekers in five niches — development,
design, video, 3D graphics and Web3 — and has two sections, orders and
vacancies. Stage 1 is tuned for recall and lets through almost anything that
might be an order or a vacancy in those niches. Stage 2 is the strict gate: a
clean order and a vacancy each make a card for the users — a vacancy's card
says so; a doubtful order is stored and counted and sent to nobody, though an
admin's `/last` shows it — and anything it rejects (work outside the niches,
self-promo, ads, digests, bait, closed or unpaid work) is counted in `/stats`
but never delivered.

Every order that survives all of that and turns out to be new makes a card,
as stage 2 read it: no model is asked anything more about it. The message
itself is kept whole with the order, in `orders.text`. Whoever writes to the client
presses [«Отписал»](docs/bot.md#отписал-written-to-the-client) on their own card, and `/stats`
counts per feed how often users actually went for its orders. A card that is a
bot's gets [«Блок»](docs/bot.md#блок-authors-whose-posts-are-not-read) from an admin, and
nothing its author posts on that platform is read again. A
[Team](docs/bot.md#team-a-feed-into-a-group) group reads its cards together,
and [«Беру»](docs/bot.md#беру-a-groups-card-taken) says who took each order.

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
| `core/llm.py` | stage 1 batch classifier, stage 2 parser and their prompts; the fallback along each model chain |
| `core/dedup.py` | fingerprint, word overlap, fuzzy match |
| `core/pipeline.py` | the sink, batching, dedup, what reaches no chat, publish |
| `core/registry.py` | the `Source` protocol, loading by name, the supervisor |
| `core/notify.py` | the three hooks the core reaches the outside world through |
| `core/logs.py` | the log line rules and the ring buffer `/logs` reads |
| `core/niches.py` | the catalog of niches and sub-niches: keys, labels, the lines stage 2's prompt lists |
| `core/facts.py` | what is read out of every post stage 2 lets through: section, niches, the pay in dollars, country, a vacancy's company |
| `core/users.py` | a user's record and settings; what each plan allows (`allows`), its price, and what a payment adds |
| `core/match.py` | who a post goes to: each reader's settings held against its facts, no model asked |
| `delivery/telegram.py` | the bot: commands, rendering, delivery, recap, the owner's view and the broadcast |
| `delivery/account.py` | the users' side of the bot: `/start` and the setup, `/settings`, `/me`, `/pause`, `/resume`, `/stop`, the gate that turns a banned user away |
| `delivery/billing.py` | `/tariff`, the invoice, and the loop that settles payments and ends plans — see [billing](docs/billing.md) |
| `delivery/outbox.py` | the sender: every message owed to users, out of the `outbox` table at Telegram's pace (`SEND_RATE`) |
| `delivery/texts.py`, `delivery/texts_en.py` | every word a user reads, in Russian and in English |
| `delivery/groups.py` | a Team group's chat: binding it by its link, the bot removed or muted there, a group made a supergroup, `/settings` in a group |
| `delivery/heartbeat.py` | the pulse a monitor outside the box alerts on when it stops: `HEARTBEAT_URL`, requested while the bot is well — see [watched from outside](docs/operations.md#watched-from-outside) |
| `sources/*/store.py` | each platform's own tables — chat list, subreddits, cursors, ledgers — on the core's connection |
| `sources/telegram/` | MTProto reader: live events + history polling |
| `sources/reddit/` | subreddits, read through Monid by the call (`poller.py`, its client `monid.py`); the Arctic Shift archive's reader (`adapter.py`, `arctic.py`) is kept, switched off by `REDDIT_PROVIDER` |
| `sources/hn/` | Hacker News hiring threads, read off `hn.algolia.com`; `api.py` is the client, `threads.py` the list |
| `sources/boards/` | job boards read off their RSS feeds and APIs; `feeds.py` is the client and the readers, `boards.py` the list |
| `sources/mail/` | forum job boards: IMAP reader, header filter, into the queue |
| `sources/mail/auth.py` | who vouches for a letter: Gmail's DKIM verdict, read off the wire, that both the forum and the LinkedIn checks rest on ([docs/mail.md](docs/mail.md)) |
| `sources/mail/linkedin.py` | LinkedIn job alerts in the same mailbox: signature check, letter → a post per role ([docs/mail.md](docs/mail.md#linkedin-job-alerts-by-mail)) |
| `__main__.py` | validation, wiring, one supervised task per source |
| `scripts/login.py` | mint `TG_SESSION`, once, on your own machine |
| `scripts/replay.py` | `dump` a Telegram chat's messages to a capture; `run` a capture through the real pipeline — always into `replay-scratch.db` (or `REPLAY_DB`) with `DRY_RUN` on, so the production `.env` is safe to source |
| `scripts/deploy.sh`, `deploy/tgparser.service.in` | the deploy on the VPS and the systemd unit it renders — see [deployment](docs/operations.md#deployment) (repo root) |
| `scripts/backup.py`, `deploy/tgparser-backup.*.in` | the daily checked copy of the database, made while the bot runs, its timer, and the restore — see [backups](docs/operations.md#backups) (repo root) |
| `scripts/mailprobe.py` | dump real forum and LinkedIn letters, read-only, to check the filter; `-o` writes them as `replay.py` input, `--save` as `.eml` |
| `scripts/redditprobe.py` | try a Monid key on real subreddits: how fresh, what it cost, the balance; `-o` writes the posts as `replay.py` input. Every page is a paid call |
| `scripts/hnprobe.py` | dump real HN threads, read-only, as `replay.py` input |
| `scripts/boardprobe.py` | read the real job boards, read-only, as `replay.py` input |
| `scripts/dump_all.py` | on the VPS: every chat's last days, each message with what the pipeline did with it, plus the journal, `orders` and the counters — for testing the prompts; read-only on the database |
| `scripts/eval.py` | how many real orders the two gates let through, on a labelled set: per stage, per model, per run — see [testing the gates](docs/operations.md#testing-the-gates) |
| `scripts/capture.py` | the capture format `replay.py`, `eval.py` and `dump_all.py` share |
| `evals/` | labelled sets for `eval.py`; `hard_cases.jsonl` is the edge cases the gates are most likely to get wrong (repo root) |
| `scripts/llmprobe.py` | try every model the chains name: listed, JSON mode, latency, rate-limit headers, `--burst` for the real limit |
| `scripts/screens.py` | every screen of the bot as a person sees it, `tests/test_ux.py`'s walk written out to read, in either language — see [the screens](docs/operations.md#the-screens-all-of-them) |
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

A run on your own machine needs a bot token and a Telegram session of its
own, never production's: two bots on one token split the updates between
them, and two clients on one `TG_SESSION` can get it revoked. On one database
a second bot refuses to start ([one bot per database](docs/operations.md#deployment)).

`SOURCES` decides what is read — `telegram` alone by default. Each source
validates its own environment at startup, so a deployment that reads only
Reddit never has to invent a `TG_SESSION`. An admin stops reading one of them
from the bot with `/off <name>` and resumes it with `/on <name>`, with no
deploy ([docs/bot.md](docs/bot.md#switching-a-platform-off)). Always required: `BOT_TOKEN`,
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
| [reddit.md](docs/reddit.md) | subreddits through Monid: its settings, what was measured first, what counts as new, how often each subreddit is read and what a day costs, the routes and what each failure does, the alerts, trying a key; then the Arctic Shift reader, switched off | `sources/reddit/`, `scripts/redditprobe.py` |
| [hn.md](docs/hn.md) | the monthly hiring threads off Algolia: which threads, finding them each month, reading their comments, retries, replaying real threads with `hnprobe.py` | `sources/hn/`, `scripts/hnprobe.py` |
| [boards.md](docs/boards.md) | the job boards: which ones and why only those, what is read from each and on what terms, the board's own ledger of listings, first reads, validators, a listing as a post, refusals and quiet boards, `boardprobe.py` | `sources/boards/`, `scripts/boardprobe.py` |
| [mail.md](docs/mail.md) | the read-only mailbox: forum topics picked by their headers and checked by DKIM (`MAIL_FORUM_DKIM`), LinkedIn alerts checked by DKIM and read by the line, roles, the cursor, alerts, `mailprobe.py` | `sources/mail/`, `scripts/mailprobe.py` |
| [bot.md](docs/bot.md) | every command and card button, the command menu, the users and their settings, the outbox, the owner's view (`/users`, `/user`, `/ban`, `/forget`, `/plan`, `/broadcast`), the personal data kept and a request to erase it, `/status`, `/llm`, `/logs` and the log line rules, `/mail`, `/last`, «Отписал» and «Блок»; Team groups — binding, who sets them up, the bot removed or moved — and «Беру» | `delivery/telegram.py`, `delivery/outbox.py`, `delivery/groups.py`, `core/notify.py`, `core/logs.py` |
| [billing.md](docs/billing.md) | the plans and what each allows, the trial, profiles and how a user is matched on them, the default plan's delay and daily cap, `/tariff`, paying in Telegram Stars and through Heleket, and the stub without either, settling by polling, a plan's end and its reminder, `/plan` with days; Team, a group's plan, and the `groups` table | `core/users.py`'s plans, `delivery/billing.py`, the profile screens in `delivery/account.py`, `telegram._queue` |
| [stats.md](docs/stats.md) | the `stats` counters per feed, per platform and per model, the shapes of `/stats`, the daily recap, how long counters and orders are kept | a counter, `/stats` or the recap |
| [pipeline.md](docs/pipeline.md) | the five niches and the two sections; stage 2's strict gate: the reject reasons, `evidence`, tiers A, B and V, title-only vacancies; what is read out of every post — niches, the pay in dollars, country and currency; who gets a post; the three dedup passes | `core/pipeline.py`, `core/dedup.py`, `core/match.py`, the stage prompts in `core/llm.py` |
| [llm.md](docs/llm.md) | providers and `MODEL_*` chains, going around a failing model, the reserve and what it costs; what happens when every model is down | the calls in `core/llm.py`, the providers in `core/config.py`, `scripts/llmprobe.py` |
| [operations.md](docs/operations.md) | `DRY_RUN`, the model settings and the upgrade note; deploying, by hand and on every push to `main`; the heartbeat a monitor outside the box listens for; backups and the restore; the journal; `scripts/eval.py`; the self-check | `scripts/deploy.sh`, `deploy/`, `.github/`, `delivery/heartbeat.py`, `scripts/backup.py`, the journal, `scripts/eval.py`, `scripts/dump_all.py`, the tests |

## Design history

The `docs/*-plan.md` files are the plans the bigger features were built from,
written in Russian, with the measurements and the decisions behind them. They
describe how those features were decided, not how they work now, and may not
match current behaviour: where a plan and an area doc disagree, the area doc
is right. Some of what they build on has since been removed (see
[decisions](docs/product/decisions.md)).

- [hn-orders-plan.md](docs/hn-orders-plan.md) — Hacker News as a source of orders.
- [linkedin-alerts-plan.md](docs/linkedin-alerts-plan.md) — LinkedIn job alerts, read through the mailbox.
- [multi-provider-plan.md](docs/multi-provider-plan.md) — free providers in front, a paid OpenRouter model in reserve.
