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
| `/add <@chat>` | anywhere | admin | monitor a chat or channel |
| `/remove <@chat>` | anywhere | admin | stop monitoring it |
| `/list` | anywhere | admin | sources, topics, subscriber count |

`/bind` reads `chat_id` and `message_thread_id` off the message it is sent in,
so there are no ids to look up by hand. In a group without topics it binds the
group itself.

## Reading modes

A source is probed when added. Publicly readable chats are polled on a timer
and the account never joins them (`🔵`). Chats that require membership are
joined and consumed from the live update stream (`🔴`), with a periodic sweep
covering disconnects.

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
