# tg-parser

Telegram order-hunting bot. A user account reads freelance chats over MTProto,
a two-stage LLM pipeline picks out real client orders, and a bot delivers each
one to a group topic and to team members' DMs.

Stage 1 is tuned for recall on IT orders and lets almost anything development-\
shaped through. Stage 2 is the strict gate: a clean order goes to the group feed
and to DMs, a doubtful one goes to DMs only, and anything it rejects as not-IT
work for hire (self-promo, ads, digests, bait, non-dev roles) is counted in
`/stats` but never delivered.

Every order that survives all of that and turns out to be new also gets a
drafted first message to the client, one button-tap away from the card.

See [PROJECT.md](PROJECT.md) for scope and rationale.

## Layout

| File | Role |
|---|---|
| `src/tgparser/config.py` | env-driven settings, fail-fast validation |
| `src/tgparser/db.py` | SQLite schema and queries |
| `src/tgparser/reader.py` | MTProto reader: live events + history polling |
| `src/tgparser/llm.py` | stage 1 batch classifier, stage 2 parser, reply drafter |
| `src/tgparser/pipeline.py` | batching, dedup, drafting, publish |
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
| `/stats [days]` | anywhere | admin | per-chat message counts by pipeline stage |
| ✍️ button on a card | anywhere | anyone | the drafted reply, sent to your own DM |

`/bind` reads `chat_id` and `message_thread_id` off the message it is sent in,
so there are no ids to look up by hand. In a group without topics it binds the
group itself.

## Stats and the daily recap

Every message is counted per chat, per day, per stage, in the `stats` table:

| Metric | Meaning |
|---|---|
| `seen` | claimed off the chat and queued |
| `cheap` → `passed` | went through the stage-1 classifier / survived it |
| `smart` | cost a stage-2 parse on the expensive model |
| `orders` | became a new tier-A order |
| `maybe` | became a new tier-B card (DMs only) |
| `replies` | got a drafted reply to the client |
| `dupes` | collapsed into an order already seen — reposted, or found elsewhere |
| `dropped` | stage 2 found no offer of work at all |
| `rej:<reason>` | why stage 2 refused to call it an order — see below |

Stage 1 batches messages from *different* chats into one request, so the cheap
model is billed per request but counted per message — per-chat request counts
would be meaningless. The gap between `cheap` and `passed` is what the batching
saves; the gap between `smart` and `orders` is what the classifier lets through
by design, since it is tuned for recall.

`/stats` reports today by default, `/stats 7` the last seven days. The same
report is pushed to every DM subscriber at `RECAP_HOUR` in `RECAP_TZ`, covering
the previous full day. Bound group topics never receive it — they are order
feeds, and a daily report there is noise for everyone but the admin. The send is
claimed atomically per day, so restarting inside the recap hour cannot resend it.

Counters are keyed by day and never pruned (a handful of rows per chat per day),
unlike `seen`, `orders` and `deliveries`, which `prune_seen` drops after a week
— or after `DEDUP_WINDOW`, if that is set longer, because dedup cannot match
against an order that is no longer there. That horizon also means the top-stack
line in a long `/stats` range only reflects orders still on disk.

The report is sent with `sendRichMessage`: a heading, a summary line, a table of
sources, and a footer. If the server rejects it, delivery falls back to plain
text with the same numbers.

## The strict gate

Stage 2 sees one message with its context on the expensive model, so it is where
the criteria belong. It returns two extra fields:

* `reject` — the first criterion the message fails, or null:

  | Reason | What it catches |
  |---|---|
  | `not_dev` | SMM, ads, copywriting, SEO, mass-mailing, standalone/presentation design, marketplace managers, support |
  | `vacancy` | full-time in-house employment, even for a developer |
  | `ad` | course or channel promos, service offers, affiliate posts |
  | `self_promo` | a freelancer or studio advertising themselves, or a CV |
  | `digest` | several unrelated openings in one post — not one order |
  | `no_task` | money and urgency but no deliverable: the classic bait |

* `dev_evidence` — a fragment copied verbatim out of the message that names the
  thing to build or the stack to build it with.

A card reaches tier A only when `reject` is null **and** the quote is found in
the text the model was actually shown. That second half is the part a model
cannot fake: an ad for WhatsApp-blasting work has no buildable deliverable to
cite, so it lands in tier B however confidently it was written.

Reasons in `DROP_REASONS` (default `not_dev ad self_promo digest no_task`) end
delivery there — the counter still moves, no card is sent. `vacancy` is the one
reject that stays deliverable, as a tier-B card in DMs with the reason on it: an
in-house dev role is still IT and the operator decides. Set `DROP_REASONS` to a
different space-separated list, or to nothing, to change that.

## When the provider dies

Every LLM failure is handled quietly by design — stage 1 passes the batch
through, stage 2 returns nothing — so an expired subscription or a revoked key
looks like a bot that simply stopped finding orders. After
`LLM_ALERT_AFTER` consecutive failed requests (default 3) the admins get a DM
with the error text, repeated every `LLM_ALERT_EVERY` seconds (default 1800)
while it lasts, and once more when the provider answers again. Alerts never
reach a bound topic, and a failed alert is logged rather than raised.

## Reposts and duplicates

The same order shows up more than once: copied between chats, bumped the next
morning, or — the case that used to slip through — deleted and posted again a
few hours later. A reposted message carries a new id and a new link, so nothing
upstream recognises it, and `DEDUP_WINDOW` used to forget it after 30 minutes.
It is a day now, and the matching runs in three passes, cheapest first:

| Pass | Catches | Cost |
|---|---|---|
| `text_hash` of the message | a verbatim repost, incl. deleted-and-resent | one indexed lookup, **before** stage 2 |
| stemmed word overlap | throws out everything unrelated | a set intersection per candidate |
| `SequenceMatcher` on the parsed fields | a repost that was reworded | full ratio, only on what survived |

The first pass is the one that pays for itself: an exact repost is folded into
its original without the expensive model ever seeing it again. It hashes word
characters only, so an added emoji, a swapped dash or re-flowed whitespace is
still the same message; an appended "UP, ещё актуально" is not, and falls
through to the fuzzy passes.

The middle pass exists because `SequenceMatcher`'s own cheap bound is useless
here — it compares character counts, and two unrelated Russian orders of similar
length score about 0.7 on that, right at the threshold. Comparing the first five
characters of each word (enough to survive Russian case endings) puts unrelated
orders under 0.3 and real reposts over 0.5, which is what makes scanning a day
of orders cost ~2 ms instead of ~150 ms.

The last pass takes `DEDUP_RATIO_CLIENT` (0.6) instead of `DEDUP_RATIO` (0.72)
when both orders name the same client: one person reposting their own task
rewrites more of it than a copy-paste between two chats does.

A repost never re-sends a card. It is appended to the original's link list and
the card already sent is edited in place — which matters most exactly when the
first message was deleted, since that link is now dead.

## Drafted replies

A new order also gets a first message to the client. There is no template behind
it, on purpose: a template fixes the shape — one paragraph on us, two or three
questions — and the shape is exactly what should differ between "сверстать
лендинг" and a year of app development. Three questions on a five-page landing
read as a form letter; two sentences on a long-term product read as not having
read the brief.

So `llm.REPLY_PROMPT` describes a range instead, and makes the model place the
order on it before writing:

| The order reads as | The reply gets |
|---|---|
| a small, well-specified task — a landing, a fix, a script, a simple bot | two to four sentences, at most one question, the next step |
| a medium project — a bot with integrations, a shop with a backend, an MVP | a short paragraph on the task and the fit, one to three pointed questions |
| a large or long-term engagement — an app from scratch, ongoing development, a team | the scope in the client's terms, how we would approach it, the three to five questions that shape an estimate, an offer of a call |

Those are anchors, not boxes: a big order with an exhaustive brief gets fewer
questions than a two-line "нужно приложение". The model also answers what the
post itself asks for — a portfolio, a rate, a form to fill — and acknowledges
stated conditions like "только ИП". It is told to ask only what the message
leaves open and what changes the estimate, never what the post already answers,
and never to invent prices, deadlines or a track record.

The one fixed part is `llm.REPLY_ABOUT_US`: who we are, what we do and how we
talk. Every fact a draft states about the team comes from there, so a change of
positioning is a change in that block, not in the prompt. The model returns its
read of the order's size next to the draft; it is logged, not stored, so a
replay run shows whether small orders are actually getting short replies.
`REPLY_MAX_CHARS` (1200) is a ceiling for the largest orders, not a target — a
small task is expected to land well under half of it.

The draft does not go on the card. A bound topic is read by the whole team and
only one of them writes to that client, so the card carries a **✍️ Черновик
ответа** button instead: tapping it sends the draft to that person's DM as a
code block, which Telegram gives a one-tap copy. Someone who has never run
`/start` is told so rather than silently getting nothing.

Drafting costs one more request on the expensive model, so it runs only for
orders that are new (a repost is folded in long before) and only for the tiers
in `REPLY_TIERS` — tier A alone by default. Set it to `a b` to draft for
doubtful cards too, or leave it empty to turn the feature off. The call is
capped by `REPLY_TIMEOUT`: delivery waits on the draft, so a provider that hangs
loses the draft, never the order.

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

`deploy/tgparser.service.in` is a template, not a unit: `scripts/deploy.sh`
renders `@WORKDIR@`, `@UV@` and `@HOME@` out of the checkout it is run from and
installs the result. Nothing is copied by hand and nothing needs editing when
the checkout does not live where the repo guessed, so first run and every run
after it are the same command on the VPS:

```bash
./scripts/deploy.sh
```

It pulls, `uv sync --frozen`s, runs the self-check, reinstalls the unit and
`daemon-reload`s **only if the rendered unit changed**, restarts, and waits
three seconds to confirm the process stayed up — a bad `.env` otherwise hides
behind `Restart=always`. A failing self-check aborts before anything is
restarted, so a broken commit never reaches the running bot. Set `SERVICE=` to
deploy a second instance under another unit name, or `SKIP_PULL=1` to redeploy
the working tree as it stands without fetching.

Those three paths are rendered rather than written into the repo because each
one fails quietly when it is wrong. A `WorkingDirectory` pointing at a checkout
that is not there resolves the default relative `DB_PATH` beside a database that
does not exist, so the bot starts clean and simply never finds anything; a
missing `EnvironmentFile`, or an `ExecStart` naming a `uv` that was installed
somewhere else, makes systemd refuse to spawn the process at all — which under
`Restart=always` is an invisible loop of ten-second failures rather than a
crash anybody notices.

The repo is private, so `git pull` asks for credentials. The script leaves that
to git itself: run by hand, git prompts for the username and token, hides the
input, and stores nothing. Bake the username into the remote once to be asked
for the token only:

```bash
git remote set-url origin https://nightloom-dev@github.com/nightloom-dev/tg-parser.git
```

The password prompt wants a personal access token (classic with `repo`, or
fine-grained with `Contents: Read-only`), not the account password.

Typing it every run means the deploy cannot run unattended: with no terminal the
script turns prompts off, so a cron entry fails at the pull instead of hanging.
For unattended updates the credential has to be stored somewhere, and a
read-only deploy key is the safer way to do that:

```bash
ssh-keygen -t ed25519 -N '' -f /root/.ssh/tgparser_deploy -C tgparser-vps
```

Add the public key under the repo's Settings → Deploy keys **without** write
access, point the remote at `git@github.com:nightloom-dev/tg-parser.git`, and
cron can run `./scripts/deploy.sh` on a timer. Never put a token in `.env`: that
file is loaded into the bot process wholesale via `EnvironmentFile`, and a
classic PAT grants write access to every repository you own.

## Tests

```bash
uv run python test_pipeline.py
```
