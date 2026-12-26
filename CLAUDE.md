# Notes for Claude Code

What the project does and why each piece works the way it does is in one doc
per area under `docs/`, indexed in [README.md](README.md#docs-index). Read the
doc for the code you touch, from the table below; this file is only what an
agent needs before changing anything. Never read README.md, a doc or a test
file whole when grep finds the part you need. The product being built —
vision, milestones, decisions — is described in [docs/product/](docs/product/).

## Which doc to read

Paths under `src/tgparser/` are written without it; the rest are from the repo
root. `core/`, `sources/` and `delivery/` have a `CLAUDE.md` of their own.

| Code | Read |
|---|---|
| `core/models.py`, `core/registry.py`, `__main__.py`, a new platform | [sources.md](docs/sources.md) |
| `core/pipeline.py` | [pipeline.md](docs/pipeline.md), [the journal](docs/operations.md#the-journal) |
| `core/llm.py` | [llm.md](docs/llm.md) + [pipeline.md](docs/pipeline.md) |
| `core/niches.py`, `core/facts.py` | [pipeline.md](docs/pipeline.md), and [docs/product/](docs/product/) for what users pick |
| `core/match.py`, `core/users.py` | [pipeline.md](docs/pipeline.md#who-gets-a-post), [bot.md](docs/bot.md#users-setup-settings-and-who-gets-cards) |
| `core/dedup.py` | [pipeline.md](docs/pipeline.md#reposts-and-duplicates) |
| `core/bots.py` | [pipeline.md](docs/pipeline.md#is-the-author-a-bot) |
| `core/store.py` | the doc of the table: [pipeline.md](docs/pipeline.md), [stats.md](docs/stats.md), [bot.md](docs/bot.md), [the journal](docs/operations.md#the-journal) |
| `core/config.py`, `.env.example` | the doc of the setting's area |
| `core/notify.py`, `core/logs.py` | [bot.md](docs/bot.md) |
| `delivery/telegram.py` | [bot.md](docs/bot.md), [stats.md](docs/stats.md); what a card says in [pipeline.md](docs/pipeline.md) |
| `delivery/billing.py`, the plans in `core/users.py`, the profiles | [billing.md](docs/billing.md), [bot.md](docs/bot.md#users-setup-settings-and-who-gets-cards) |
| `delivery/outbox.py` | [bot.md](docs/bot.md#users-setup-settings-and-who-gets-cards) (the outbox), [stats.md](docs/stats.md) |
| `delivery/groups.py`, the `groups` and `takes` tables | [bot.md](docs/bot.md#team-a-feed-into-a-group), [billing.md](docs/billing.md#team-a-groups-plan) |
| `delivery/heartbeat.py` | [operations.md](docs/operations.md#watched-from-outside) |
| `sources/telegram/`, `scripts/login.py` | [sources.md](docs/sources.md#reading-modes-telegram) |
| `sources/reddit/`, `scripts/redditprobe.py` | [reddit.md](docs/reddit.md) |
| `sources/hn/`, `scripts/hnprobe.py` | [hn.md](docs/hn.md) |
| `sources/boards/`, `scripts/boardprobe.py` | [boards.md](docs/boards.md) |
| `sources/mail/`, `scripts/mailprobe.py` | [mail.md](docs/mail.md) |
| `scripts/llmprobe.py` | [llm.md](docs/llm.md) |
| `scripts/deploy.sh`, `deploy/`, `.github/workflows/` | [operations.md](docs/operations.md#deployment) |
| `scripts/backup.py`, `deploy/tgparser-backup.*` | [operations.md](docs/operations.md#backups) |
| `scripts/eval.py`, `evals/` | [operations.md](docs/operations.md#testing-the-gates) |
| `scripts/replay.py`, `scripts/capture.py`, `scripts/dump_all.py` | [the journal](docs/operations.md#the-journal), and the doc of the source replayed |
| `test_pipeline.py`, `tests/` | [operations.md](docs/operations.md#tests) |
| `tests/test_ux.py`, `scripts/screens.py` | [operations.md](docs/operations.md#the-screens-all-of-them), [bot.md](docs/bot.md) |

## Commands

```bash
uv sync                          # Python 3.13+, uv
uv run python test_pipeline.py   # the self-check: the only test suite, and the deploy gate
uv run python scripts/eval.py evals/hard_cases.jsonl   # after a prompt change (needs a provider key)
```

`test_pipeline.py` is the single entry point, with no framework: the same
command and the same deploy gate, while the checks themselves live in
`tests/test_<area>.py` modules and the shared fakes in a helper module under
`tests/`. New logic gets a check in the `tests/` module for its area. It needs
no secrets — an in-memory database, a fake bot token, a fake provider.

## Production

**A push to `main` is a deploy.** `.github/workflows/deploy.yml` sshes into
the VPS and runs `scripts/deploy.sh`, which pulls, runs the self-check and
restarts the bot. Work on a branch; `main` is what the team's feed runs on.

Never point a script at the production database or run one with `DRY_RUN`
off unless asked. `scripts/replay.py` and `scripts/eval.py` force a scratch
database and `DRY_RUN` on by themselves.

## Rules the code is built around

- **No post is lost silently.** A post is claimed and written to `pending` in
  one transaction and leaves it only with a verdict or with its card queued in
  the `outbox`, which a restart sends on from where it stopped. A
  new failure path re-reads and lets the claim ledger drop repeats rather than
  skipping ahead; a loss that cannot be avoided is counted in `/stats` and
  alerted with what was lost.
- **Dependencies point inwards.** `core/` never imports a platform SDK or an
  adapter; the self-check asserts it. A platform is a package under
  `sources/<name>/` with its own `store.py` for its own tables.
- **The mailbox is read-only.** `EXAMINE` and `BODY.PEEK` only; never `STORE`,
  `DELETE` or `CLOSE`.
- **No site whose rules forbid scripts is read:** the n8n and Make forums,
  LinkedIn, Skool, Discord. Their content arrives by mail or not at all.
- **Nothing secret in logs or the repo:** tokens, sessions, letter bodies.
  `*.eml` captures carry live tokens and stay out of git.

## Conventions

- Code, comments, docs and commits are in English; everything the bot says to
  its users is in Russian and in English (`delivery/texts.py`,
  `delivery/texts_en.py` — a text is written in both), and to its admins in
  Russian.
- Comments explain why, in full sentences, like the code around them.
- Commits: `feat(scope): …`, `fix(scope): …`, `refactor(scope): …` — scope is
  the area (`bot`, `reddit`, `mail`, `llm`, `pipeline`, …), the subject says
  what changed for the team.
- A change in behaviour updates the doc for that area under `docs/` (and
  README's index if a doc is added or renamed) in the same commit. A new
  setting goes into `.env.example` with a comment, and into its area's doc
  when it needs more than a line.
- Dependencies are aiogram, telethon, openai and aiohttp. Add one only when the
  standard library and these cannot do it.
