# Notes for Claude Code

What the project does and why each piece works the way it does is in
[README.md](README.md). It is long; read the section for the part you touch.
This file is only what an agent needs before changing anything.

## Commands

```bash
uv sync                          # Python 3.13+, uv
uv run python test_pipeline.py   # the self-check: the only test suite, and the deploy gate
uv run python scripts/eval.py evals/hard_cases.jsonl   # after a prompt change (needs a provider key)
```

`test_pipeline.py` is one file with no framework: every `test_*` function in
it runs in name order. New logic gets a check there. It needs no secrets — an
in-memory database, a fake bot token, a fake provider.

## Production

**A push to `main` is a deploy.** `.github/workflows/deploy.yml` sshes into
the VPS and runs `scripts/deploy.sh`, which pulls, runs the self-check and
restarts the bot. Work on a branch; `main` is what the team's feed runs on.

Never point a script at the production database or run one with `DRY_RUN`
off unless asked. `scripts/replay.py` and `scripts/eval.py` force a scratch
database and `DRY_RUN` on by themselves.

## Rules the code is built around

- **No post is lost silently.** A post is claimed and written to `pending` in
  one transaction and leaves it only with a verdict or with its card sent. A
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
  people is in Russian.
- Comments explain why, in full sentences, like the code around them.
- Commits: `feat(scope): …`, `fix(scope): …`, `refactor(scope): …` — scope is
  the area (`bot`, `reddit`, `mail`, `llm`, `pipeline`, …), the subject says
  what changed for the team.
- A change in behaviour updates README.md in the same commit. A new setting
  goes into `.env.example` with a comment, and into README when it needs more
  than a line.
- Dependencies are aiogram, telethon, openai and aiohttp. Add one only when the
  standard library and these cannot do it.
