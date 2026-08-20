# Tg-parser

## What This Is

A Telegram order-hunting bot for a small freelance team. A dedicated Telegram
user account reads 10-50 public freelance chats and channels via MTProto, an
LLM pipeline decides which messages are real client orders and extracts their
key fields, and a Telegram bot delivers each find as a formatted notification
to the direct messages of the 2-3 team members. Everyone receives the same
notifications — no per-user roles or filters.

## Core Value

No real order goes unseen, and a notification lands within 3-5 minutes of the
message being posted.

## Requirements

### Validated

(None yet — ship to validate)

### Active

- [ ] Monitor 10-50 Telegram chats/channels through a dedicated user account (MTProto)
- [ ] Detect new messages continuously with a 3-minute catch-up sweep so nothing is lost across restarts or disconnects
- [ ] Feed each candidate message together with a few preceding messages so multi-message orders and thread context are understood
- [ ] Stage 1: cheap LLM pass classifies each candidate as order / not-an-order
- [ ] Stage 2: expensive LLM pass parses confirmed orders into structured fields
- [ ] Extract per order: role, stack, budget (when stated), description, red flags / downsides, client username, link to the source message
- [ ] Collapse the same order reposted across multiple chats into a single notification carrying every source link
- [ ] Deliver each order as a formatted message to the direct chat of every subscribed team member
- [ ] Manage the monitored-chat list through bot commands (add / remove / list) — no server access needed
- [ ] Run unattended 24/7 on a VPS, surviving restarts, network drops, and Telegram rate limits
- [ ] Persist processed-message state so a restart never re-notifies old orders and never skips new ones

### Out of Scope

- Per-user roles, stacks, or personal filters — all 2-3 users get identical notifications; adds config surface for no current benefit
- Interactive notification buttons (taken / hide / favorite) — users only read; no coordination need stated
- Feedback learning loop that tunes the prompt from user reactions — depends on interaction data that v1 does not collect
- Multi-tenant product for external users — internal team tool only
- Auto-replying to clients or any outbound posting from the user account — massively raises ban risk and is not wanted
- Non-IT orders — scope is IT freelance (development, design, devops)
- Web dashboard or search UI over past finds — direct messages are the entire interface for v1

## Context

**Technical environment:**
- Telegram Bot API cannot read chats the bot has not been added to, which rules
  it out for reading third-party freelance channels. A user account on MTProto
  is the only way to read arbitrary public chats — hence the account/bot split:
  the user account reads, the bot writes.
- MTProto client libraries expose a live event stream for new messages in
  addition to history polling. Live events plus a periodic catch-up sweep is
  the standard pattern for "never miss, arrive fast" and is expected to beat
  the originally sketched pure 3-minute polling on both latency and request
  volume. To be settled during research.
- The LLM provider is an OpenAI-compatible API, but not necessarily OpenAI
  itself. All model calls must go through the OpenAI-compatible interface so
  the provider and model can be swapped by configuration alone.
- Volume estimate: 10-50 chats produce hundreds of messages per hour, the vast
  majority of which are chatter. This is what drives the two-stage LLM design.

**Prior decisions carried from the initial idea:**
- The original sketch was "poll every 3 minutes, send each message plus some
  preceding messages to the LLM, one such flow per chat". The context-window
  idea is kept; the polling mechanism and the single-stage LLM call are open
  for improvement.
- The context window ("N messages before") was explicitly described as
  changeable, not fixed.

**Known risks to address:**
- A Telegram user account reading 10-50 chats can be flagged or banned.
  Mitigation direction: a dedicated throwaway account, conservative request
  pacing, and correct handling of FLOOD_WAIT.
- Deduplication across chats is not trivial — reposts are usually reworded,
  not byte-identical.

## Constraints

- **Latency**: An order must reach the team's DMs within 3-5 minutes of posting — freelance orders are claimed fast; a late notification is worthless
- **Recall over precision**: Missing a real order is a failure; extra noise is acceptable — the team explicitly accepts false positives to avoid false negatives
- **Tech stack**: MTProto user account for reading, Telegram bot for delivery — the Bot API cannot read third-party chats
- **AI provider**: OpenAI-compatible API, provider-agnostic — the actual provider is not OpenAI and may change
- **Cost**: Two-stage LLM pipeline is mandatory — sending every message to an expensive model at this volume is not affordable
- **Deployment**: VPS, 24/7, unattended — must auto-restart and self-recover without manual intervention
- **Account safety**: Conservative Telegram request pacing — a banned user account takes the whole system down
- **Team size**: 2-3 users, no role separation — do not build multi-tenant machinery

## Key Decisions

| Decision | Rationale | Outcome |
|----------|-----------|---------|
| Read with an MTProto user account, deliver with a bot | The Bot API cannot see chats where the bot is not a member; third-party freelance channels will never add it | — Pending |
| Two-stage LLM: cheap classifier, then expensive parser | Hundreds of messages per hour across 10-50 chats; one expensive call per message is not affordable | — Pending |
| Send preceding messages as context to the LLM | Orders are frequently split across several consecutive messages and are unreadable in isolation | — Pending |
| Collapse cross-chat duplicates into one notification | The same order is routinely reposted to many channels; per-chat notifications would flood the DMs | — Pending |
| Notifications are read-only, no action buttons | Nobody asked to track order status; buttons would add state and UI for no stated need | — Pending |
| Manage monitored chats via bot commands, not a config file | The list changes often and the team should not need SSH access to edit it | — Pending |
| Optimize for recall, accept false positives | The user stated precision can be sacrificed; a missed order is the real failure mode | — Pending |
| Prefer MTProto live events plus a periodic catch-up sweep over pure polling | Live events cut latency to seconds and reduce request volume; the sweep covers disconnects and restarts. Revisits the original 3-minute-poll sketch | — Pending, confirm in research |
| Stack chosen during research, no preference stated | The user has no stack preference; the MTProto library ecosystem should drive the choice | — Pending |

## Evolution

This document evolves at phase transitions and milestone boundaries.

**After each phase transition** (via `/gsd-transition`):
1. Requirements invalidated? → Move to Out of Scope with reason
2. Requirements validated? → Move to Validated with phase reference
3. New requirements emerged? → Add to Active
4. Decisions to log? → Add to Key Decisions
5. "What This Is" still accurate? → Update if drifted

**After each milestone** (via `/gsd-complete-milestone`):
1. Full review of all sections
2. Core Value check — still the right priority?
3. Audit Out of Scope — reasons still valid?
4. Update Context with current state

---
*Last updated: 2026-08-20 after initialization*
