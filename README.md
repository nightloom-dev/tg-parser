# tg-parser

Telegram order-hunting bot. A user account reads freelance chats over MTProto,
a two-stage LLM pipeline picks out real client orders, and a bot delivers each
one to a group topic and to team members' DMs.

See [PROJECT.md](PROJECT.md) for scope and rationale.

## Layout

| File | Role |
|---|---|
| `src/tgparser/config.py` | env-driven settings, fail-fast validation |
| `src/tgparser/db.py` | SQLite schema and queries |
| `src/tgparser/reader.py` | MTProto reader: live events + history polling |
| `src/tgparser/llm.py` | stage 1 batch classifier, stage 2 parser |
| `src/tgparser/pipeline.py` | batching, dedup, publish |
| `src/tgparser/bot.py` | commands and delivery |
| `test_pipeline.py` | self-check, no framework |

## Setup

```bash
uv sync
cp .env.example .env    # fill in api_id/hash, bot token, admin ids, LLM key
uv run python scripts/login.py   # mint TG_SESSION, run locally once
```

Then:

```bash
set -a && . ./.env && set +a && uv run python -m src.tgparser
```

## Commands

| Command | Where | Who | Effect |
|---|---|---|---|
| `/start`, `/stop` | DM | anyone | subscribe / unsubscribe your DM |
| `/bind`, `/unbind` | inside the target topic | admin | post orders into this group topic |
| `/add <@chat>` | anywhere | admin | monitor a chat, channel, or `t.me/+hash` invite |
| `/remove <@chat\|id>` | anywhere | admin | stop monitoring it |
| `/list` | anywhere | admin | sources with ids, topics, subscriber count |

`/bind` reads `chat_id` and `message_thread_id` off the message it is sent in,
so there are no ids to look up by hand. In a group without topics it binds the
group itself.

## Reading modes

A source is probed when added. Publicly readable chats are polled on a timer
and the account never joins them (`🔵`). Chats that require membership are
joined and consumed from the live update stream (`🔴`), with a periodic sweep
covering disconnects. Private invite links are always `🔴` and count against
`MAX_JOINS_PER_DAY`; if the account is already a member, no join happens and
the quota is untouched.

`/remove` matches the stored list first — by id, `@username`, or title — so a
chat that was deleted or that kicked the account can still be removed. Only if
nothing matches does it resolve the reference over the network. `/list` prints
each source's id for exactly that reason.

## Why sources store an access_hash

Telegram addresses a channel by `(id, access_hash)`, and Telethon can only turn
a bare id into the pair through its session entity cache. `TG_SESSION` is read
from the environment and never written back, so that cache starts empty on every
restart — a source added in one run became unresolvable in the next, and the
`ValueError` it raised is not an `RPCError`, so it escaped the poll loop and
killed the whole process.

So `sources.access_hash` is stored when a source is added, and the peer is
rebuilt from the table instead of the session. Rows written before that column
existed show `⚠️` in `/list` and fall back to their username; re-run `/add` on
them to store the hash. A source that still cannot be resolved is now logged and
skipped rather than taking the process down with it.

## Deployment

```ini
# /etc/systemd/system/tgparser.service
[Unit]
Description=tg-parser
After=network-online.target

[Service]
WorkingDirectory=/opt/tg-parser
EnvironmentFile=/opt/tg-parser/.env
ExecStart=/usr/bin/uv run python -m src.tgparser
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

## Tests

```bash
uv run python test_pipeline.py
```
