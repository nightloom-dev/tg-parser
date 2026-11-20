# Reviewer brief (shared by every direction)

You are one of twelve reviewers in a pre-launch review of tg-parser, run by an
orchestrator. The bot is live in production with no users yet; the owner is
about to open it to the public (Russian-speaking freelancers from the CIS,
paid plans through a crypto gateway, Team groups). Your job is to find what
must change before strangers and money arrive, in your direction only, and to
write it down so it can be verified and fixed by someone else.

The plan and the other directions are in [PLAN.md](PLAN.md) (in Russian).

## Before you start

1. Read `CLAUDE.md` at the repo root and the `CLAUDE.md` of the layer you
   review (`src/tgparser/core/`, `sources/`, `delivery/`). Use its table to
   find the docs for your code and read the sections that matter.
2. Grep `docs/product/decisions.md` for your area. A behaviour that a
   documented decision chose is **not a bug**; report it only when it is
   risky for a public launch, and say which decision it conflicts with.
3. Read the code itself, fully, for your scope. Don't stop at the docs: the
   docs say what was meant, the code is what runs.

## Rules

- **Read-only.** Do not edit, create or delete any file in the repository
  except your own findings file. No `git commit`, `git checkout`, `git stash`,
  or anything else that changes the checkout. Other reviewers share it.
- Scratch scripts go into your own scratch directory (named in your task).
  Run them from the repo root with the project on the path:
  `cd /home/user/tg-parser && PYTHONPATH=. uv run python <scratch>/x.py`.
  Set the same environment `test_pipeline.py` sets before importing the
  project (fake `BOT_TOKEN`, `DB_PATH=:memory:`, `LLM_API_KEY=x`, ...), and
  reuse the fakes in `tests/helpers.py` where they fit.
- The full self-check is `uv run python test_pipeline.py` (~30 s, green at the
  start). A filtered run: `uv run python test_pipeline.py <name-part>`.
- Never touch production: no real `.env`, no real tokens, nothing sent to
  Telegram, no script with `DRY_RUN` off. Network is allowed only for
  read-only requests to public APIs, if your task says so.
- No secrets in what you write, even if you find one: say where it is.

## What to look for

Your task lists the scope. In all of it: correctness bugs with a concrete
trigger; what breaks under real users, real volume, hostile input, restarts,
network failure and time passing (expiry, midnight, DST, month ends); and
what a public launch needs that the code doesn't do yet. Prefer depth over
breadth: one reproduced P0 is worth more than twenty style remarks.

**Prove what you can.** A finding with a repro (a scratch script using the
fakes, and its output) is `reproduced`. One you are sure of from reading is
`high`. A risk you could not confirm is `plausible`; don't rate a plausible
finding P0 unless the impact is catastrophic, and say what would confirm it.

## Severity (against a public launch)

- **P0** — must not open with it: money lost or stolen, access without
  payment or payment without access, a security hole, one user's data seen by
  another, posts lost silently or sent many times to many people, a crash or
  restart loop, a ban that kills the product, a legal stop.
- **P1** — hurts real users in the first weeks, or at 100–1000 users.
- **P2** — a real bug or risk with limited impact or a rare trigger.
- **P3** — minor, cosmetic, hardening, a nit.

## Output

Write your findings to `docs/review-2026-11/findings/<your id>-<slug>.md`, in
English, as you go (not only at the end — you may be cut off). Structure:

```markdown
# R0X — <direction>

Scope covered: <files/areas actually read>. Not covered: <what you had no time for>.

## Findings

### R0X-001 [P1] <one-line title>
- **Where:** `src/tgparser/...py:123` (`function_name`)
- **Category:** correctness | security | reliability | performance | ux | copy | docs | tests | ops | legal | cost | maintainability
- **What:** the defect, in two or three sentences.
- **Scenario:** concrete state/inputs → what goes wrong, for whom.
- **Evidence:** a short code quote, or the repro path and its output.
- **Fix:** what to change, briefly. Effort: S / M / L.
- **Confidence:** reproduced | high | plausible
- **Decision:** (only if a documented decision chose this) which one, and why it is still a risk.

## Checked and found sound
- <what you examined and why it holds — this is how the coverage is judged>

## Questions for the owner
- <decisions only the owner can take>

## Noticed outside my scope
- <one line each, with the direction it belongs to (R01..R12)>
```

Order findings by severity. Number them in your own sequence (`R04-001`, ...).

When you are done, your final message to the orchestrator is short (≤ 250
words): counts per severity, then every P0 and P1 as `ID [P] title`, then
anything you could not finish. The details live in the file.
