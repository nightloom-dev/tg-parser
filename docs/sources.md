# Sources and the Telegram reader

## Sources

A source is a package under `src/tgparser/sources/<name>/` whose `adapter`
module exposes `build()`. The object it returns needs four things:

```python
class MySource:
    name = "mysource"
    def validate(self) -> None: ...          # fail fast on bad configuration
    def titles(self) -> dict[str, str]: ...  # {Post.source: readable name}
    async def run(self, sink) -> None: ...   # read forever, sink(post) each one
```

`run` hands every post to `sink` as a `core.models.Post`:

| Field | Meaning |
|---|---|
| `source` | the feed, not the platform: `telegram:-1001234567890`, `reddit:forhire` |
| `external_id` | the platform's own id for the post, unique within `source` |
| `text`, `url`, `author`, `created_at` | the post itself |
| `context` | preceding messages, for stage 2. Empty where a platform has none |
| `about` | where it was posted — an HN thread's title, a forum board — shown to stage 2 as the setting, and never accepted as the `evidence` quote |
| `raw` | the platform's payload, kept for debugging. Core never reads it |
| `author_id` | who wrote it, as the platform tells people apart — Telegram's numeric sender id, the handle where that is the id. What [«Блок»](bot.md#блок-authors-whose-posts-are-not-read) is keyed by (`author_key`, `<platform>:<author_id>`); `None` where nobody can be told apart, and the card has no «Блок» |
| `account` | what the platform says of the author's account, for [the bot estimate](pipeline.md#is-the-author-a-bot): `"program"` — it calls the account a bot itself, `"nameless"` — no public name to write to, `"new"` — one of its newest. `()` when there is nothing to note, `None` from a platform that says none of it: the card then has no estimate |

The sink returns `False` when that `(source, external_id)` has been handled
before, and is the only place the claim ledger is written — so dedup is not
something a new platform can get subtly wrong. A post by a blocked author is
claimed there and never queued. Two optional methods,
`describe()` and `legend()`, contribute that platform's message in `/list`, and `vitals()` adds
lines under the source's own entry in `/status`. Two more, `add(ref)` and
`drop(ref)`, wire up `/add` and `/remove` for a platform whose feeds are managed
from the bot; with several of those, `owns(ref)` says which arguments are whose
(`registry.owner`), and the one without it — Telegram — takes the rest. A
source that reads more than its name says, `reads()`, lists what it reads now
as the start of the `Post.source` it stamps — the mailbox `mail`, and
`mail:li` while it reads LinkedIn's alerts — and the bot offers users only
those places to leave out (`registry.reads`).

Adding a platform is that package plus its name in `SOURCES`. The core never
names one: `registry.load` resolves adapters by import at startup, and the test
suite asserts that nothing under `core/` imports a platform SDK.

Each source runs under `registry.supervise`, which restarts it on its own with
backoff from 5s to 5 min. An expired Telegram session or a Reddit outage takes
down that adapter and nothing else — before, any unhandled exception killed the
process and `Restart=always` was the retry loop. A cancellation the source's
own code lets out — Telethon cancels its pending requests when its connection
drops — is a crash too: taken for the supervisor's own, it ended the
supervisor without a word, and the platform was never read again.

The supervisor also follows the source's switch: `/off <name>` in the bot
cancels its `run` and keeps it stopped, through restarts, until `/on <name>`
([Switching a platform off](bot.md#switching-a-platform-off)). So `run` is
cancelled in two cases, `/off` and the process stopping, and both must leave
the source able to start again in the same process: close what it opened —
the Telegram reader disconnects its client however its run ends, a crash
included, the mailbox's IMAP thread holds its lock until its request is done —
and move no cursor past a post the sink does not have. `/off` or `/on` during
a crash's backoff ends the wait at once, and `/on` starts from a clean slate.

## Reading modes (Telegram)

| Variable | Default | Meaning |
|---|---|---|
| `TG_API_ID`, `TG_API_HASH` | — | the reader account's app credentials, from my.telegram.org |
| `TG_SESSION` | — | the reader's session string, minted by `scripts/login.py` |
| `POLL_INTERVAL` | `75` | seconds between polls of the `🕓` chats |
| `SWEEP_INTERVAL` | `180` | seconds between sweeps of the `⚡` chats, for what the live stream missed |
| `MAX_JOINS_PER_DAY` | `3` | joins in any 24 hours, so the account does not look like a spammer |

A chat is probed when added. Publicly readable chats are polled on a timer
and the account never joins them (`🕓`). Chats that require membership are
joined and consumed from the live update stream (`⚡`), with a periodic sweep
covering disconnects. Each time the reader starts — the process, a restart
after a crash, `/on` — every `⚡` chat is first read from its cursor up to
now, a page at a time, and its updates wait until it is: the first update
after a stop used to move the cursor past everything posted meanwhile, which
the sweep, reading from the cursor, then never reached. An update hands its
post over and moves no cursor at all: a live chat's cursor is how far its
history has been read through, which only a read of the history — the
backlog, the sweep — knows. Moved by every update, it passed a message whose
handler failed (`database is locked`) or whose update never came (Telethon
returns nothing for a gap too long), and the sweep never read it. So a sweep
reads all a live chat said since the last one, `SWEEP_PAGE` (50) messages a
request and on while a page comes back full, the claim ledger drops what the
updates had handed over, and its log line counts only what they missed. Private invite links are always `⚡` and count against
`MAX_JOINS_PER_DAY`; if the account is already a member, no join happens and
the quota is untouched.

The quota counts joins in a ledger of their own (`tg_joins`), each written
before the join is asked for, over the last 24 hours. It used to count the `⚡`
chats added that day and still on the list, so `/remove` gave a join back and
a join whose read then failed was never counted — though both were joins to
Telegram, and a dozen in an afternoon is the signature it exists to avoid.
`/remove` still leaves the account in the chat: leaving en masse is a ban
signal of its own. The first start on a database that had a chat list before
the ledger starts it with the day's quota used, and says so in the log: the
joins of the hours before are not on record, and an empty ledger let the day
around the upgrade join the quota twice. So no chat is joined for a day after
that upgrade; one the account is in already is added as ever.

The cursor of a chat moves past every message read, text or not. It used to
move only on a new message with text, so a hundred pictures or join notices in
a row — one poll's worth — held it in place for good: every poll read the same
hundred, and nothing after them was ever read.

`/remove` matches the stored list first — by id, `@username`, or title — so a
chat that was deleted or that kicked the account can still be removed. Only if
nothing matches does it resolve the reference over the network. `/list` prints
each source's id for exactly that reason.

### A chat that cannot be read

A chat the account can no longer read — kicked or banned from it, the chat
closed or deleted — used to fail every read with a log line and nothing else,
while the round still beat: `/status` green, no alert, its orders stopped for
good. Now each failed read is counted on the chat's row (`fails`, `error`,
`failing_since`) and by its error's class in the platform's counters
(`err:ChannelPrivateError`). After `CHAT_ALERT_AFTER` (3) in a row the admins
get one alert naming the chat and what the error most likely means — the
chats that cross together in one — and one more when it reads again, not one
a round. One that reaches no admin, Telegram down, is kept and tried again
with a later round until one gets it (`notify.Owed`), as every source keeps its
alerts; it used to be marked told before it went and dropped when it reached
nobody. Kept in memory: a restart of the process forgets it, and the bot has
logged it whole. `/list` marks it `⛔` with the error; `/status` lists it under
telegram, with today's failed reads and a flood wait under way. The log has a
line when it starts failing and one when it is told, not a traceback a round.
A round in which no chat could be read is not a clean cycle, and does not beat.

An error that is the account's rather than a chat's — a session Telegram no
longer accepts, a key revoked for use in two places, an account Telegram froze
— is not counted against every chat: it ends the run as `AccountDown`, whose
words say what happened and what fixes it, and the supervisor's alert and
`/status` carry them.

The reader never logs in by itself. It connects with `TG_SESSION` and asks
who it is; it used to call Telethon's `start()`, which with a session
Telegram no longer accepts — logged out with «Завершить другие сеансы» on the
phone, revoked, the account banned: any 401 — is the interactive login and
asks stdin for a phone number. Under systemd that is `/dev/null`, so the
reader died of `EOFError` every few minutes, and that was all the alert said.
Now that is `AccountDown` too, at start or when the update loop meets it
mid-run: a new session from `scripts/login.py`, into `TG_SESSION` in `.env`,
and a restart. The supervisor keeps trying it on its usual backoff, and the
rest of the bot reads on.

A basic group that grows into a supergroup gets a new id: the old one still
reads, with nothing new in it, and the new one's messages belonged to a chat
not on the list. The old history ends in a migration notice that names the
supergroup, hash and all, so the row moves there and is read from the
supergroup's first message.

The reader before that read the notice as an empty message and moved the
cursor past it, so a group that grew up then is never met that way: it stayed
on the list under its old id, read clean and empty for ever. So every start
asks Telegram, in one request for all the basic groups listed (none listed,
no request), which of them became supergroups. One whose notice is behind its
cursor moves to its supergroup read from the newest message there, not the
first: what was said since the migration, months of it perhaps, read as new
would be as many stale cards. The admins are told which moved and about how
many messages went unread, kept until one gets it. One whose notice is still
ahead is left to the read that meets it. A request or two more per group
that moves, a second apart; a flood wait or an error leaves it all for the
next start rather than hurrying an account that a burst of requests can get
banned.

A chat just added is read back once, `HISTORY` messages, for the country they
give away ([pipeline.md](pipeline.md#what-is-read-out-of-a-post)) and nothing
else: none of them goes to the pipeline.

## Why Telegram sources store an access_hash

Telegram addresses a channel by `(id, access_hash)`, and Telethon can only turn
a bare id into the pair through its session entity cache. `TG_SESSION` is read
from the environment and never written back, so that cache starts empty on every
restart — a source added in one run became unresolvable in the next, and the
`ValueError` it raised is not an `RPCError`, so it escaped the poll loop and
killed the whole process.

So `sources.access_hash` is stored when a source is added, and the peer is
rebuilt from the table instead of the session. Rows written before that column
existed show `⚠️` in `/list` and fall back to their username; re-run `/add` on
them to store the hash. A source that still cannot be resolved is now a failed
read, counted and alerted like any other ([above](#a-chat-that-cannot-be-read)),
rather than taking the process down with it.
