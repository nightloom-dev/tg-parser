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
[profile](#order-scoring), and only a 4 or a 5 makes a card. A 5 is a scope, a
budget from $100, a post under a day old, our stack and nothing the team never
takes; a 4 is ours with one of those missing, most often the budget. A
card that goes out carries a drafted first message to the client, one
button-tap away. A staff vacancy is checked instead of scored: remote, our
stack, open to Ukraine and Czechia, or no card. The message itself is
kept whole, one tap away from the card too. Whoever writes to the client
presses [«Отписал»](#отписал-written-to-the-client) on the card, and `/stats`
counts per feed how many orders the team actually went for. A card that is a
bot's gets [«Блок»](#блок-authors-whose-posts-are-not-read) from an admin, and
nothing its author posts on that platform is read again.

In the mailbox, the headers settle which letters are new forum topics and a
DKIM check which are real LinkedIn alerts; each topic, and each role in an
alert, then goes through the same stages as a message from a chat. See
[forum job boards](#forum-job-boards-by-mail) and
[LinkedIn job alerts](#linkedin-job-alerts-by-mail).

## Layout

Three layers, and the dependencies only point inwards: sources and delivery
both know about the core, the core knows about neither. Paths below are under
`src/tgparser/`.

| File | Role |
|---|---|
| `core/models.py` | `Post` — the one shape every source produces |
| `core/config.py` | neutral settings, the LLM providers and model chains, fail-fast validation |
| `core/store.py` | SQLite schema, the claim ledger, orders, stats, the [journal](#the-journal) |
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
| `sources/mail/linkedin.py` | LinkedIn job alerts in the same mailbox: signature check, letter → a post per role ([below](#linkedin-job-alerts-by-mail)) |
| `__main__.py` | validation, wiring, one supervised task per source |
| `scripts/login.py` | mint `TG_SESSION`, once, on your own machine |
| `scripts/replay.py` | `dump` a Telegram chat's messages to a capture; `run` a capture through the real pipeline — always into `replay.db` (or `REPLAY_DB`) with `DRY_RUN` on, so the production `.env` is safe to source |
| `scripts/deploy.sh`, `deploy/tgparser.service.in` | the deploy on the VPS and the systemd unit it renders — see [deployment](#deployment) (repo root) |
| `scripts/mailprobe.py` | dump real forum and LinkedIn letters, read-only, to check the filter; `-o` writes them as `replay.py` input, `--save` as `.eml` |
| `scripts/hnprobe.py` | dump real HN threads, read-only, as `replay.py` input |
| `scripts/dump_all.py` | on the VPS: every chat's last days, each message with what the pipeline did with it, plus the journal, `orders` and the counters — for testing the prompts; read-only on the database |
| `scripts/eval.py` | how many real orders the two gates let through, on a labelled set: per stage, per model, per run — see [testing the gates](#testing-the-gates) |
| `scripts/capture.py` | the capture format `replay.py`, `eval.py` and `dump_all.py` share |
| `evals/` | labelled sets for `eval.py`; `hard_cases.jsonl` is the edge cases the gates are most likely to get wrong (repo root) |
| `scripts/llmprobe.py` | try every model the chains name: listed, JSON mode, latency, rate-limit headers, `--burst` for the real limit |
| `profile/` | `team.md` and `portfolio.md`: who we are, for the score (repo root) |
| `docs/` | the design plans behind the bigger features, with the numbers they were decided on (repo root) |
| `.github/workflows/` | `test.yml` runs the self-check on every push, `deploy.yml` deploys every push to `main` (repo root) |
| `test_pipeline.py` | self-check, no framework (repo root) |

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
`.env.example` is the full list of settings, each with a comment; this README
covers the ones whose behaviour needs more than a line.

`DRY_RUN=1` (any value but empty, `0` or `false`) is shadow mode: everything is
read, judged and stored, but cards, card edits, the recap and alerts go to the
log instead of Telegram. Commands still answer, and `/status` shows it on top.

The models are `MODEL_CHEAP`, `MODEL_SMART` and, optionally, `MODEL_SCORE` and
`MODEL_REPLY`. Each is one model on `LLM_BASE_URL`, as it always was, or a
chain of free models with a paid one behind them — see
[models and providers](#models-and-providers). Before trusting a new model with
the posts, `scripts/llmprobe.py` tries it.

> **Upgrading from the Telegram-only version:** the first start migrates the
> `seen` and `stats` tables from Telegram-shaped keys to `(source,
> external_id)`, carrying every existing row over. Nothing is replayed into the
> feed and yesterday's numbers survive. It runs once, automatically — but take a
> copy of the database first, as with any migration.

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
| `about` | where it was posted — an HN thread's title, a forum board — shown to stage 2 as the setting, and never accepted as the `dev_evidence` quote |
| `raw` | the platform's payload, kept for debugging. Core never reads it |
| `author_id` | who wrote it, as the platform tells people apart — Telegram's numeric sender id, the handle where that is the id. What [«Блок»](#блок-authors-whose-posts-are-not-read) is keyed by (`author_key`, `<platform>:<author_id>`); `None` where nobody can be told apart, and the card has no «Блок» |

The sink returns `False` when that `(source, external_id)` has been handled
before, and is the only place the claim ledger is written — so dedup is not
something a new platform can get subtly wrong. A post by a blocked author is
claimed there and never queued. Two optional methods,
`describe()` and `legend()`, contribute that platform's message in `/list`, and `vitals()` adds
lines under the source's own entry in `/status`. Two more, `add(ref)` and
`drop(ref)`, wire up `/add` and `/remove` for a platform whose feeds are managed
from the bot; with several of those, `owns(ref)` says which arguments are whose
(`registry.owner`), and the one without it — Telegram — takes the rest.

Adding a platform is that package plus its name in `SOURCES`. The core never
names one: `registry.load` resolves adapters by import at startup, and the test
suite asserts that nothing under `core/` imports a platform SDK.

Each source runs under `registry.supervise`, which restarts it on its own with
backoff from 5s to 5 min. An expired Telegram session or a Reddit outage takes
down that adapter and nothing else — before, any unhandled exception killed the
process and `Restart=always` was the retry loop.

## Reddit

Read off Reddit's own Atom feed — `https://www.reddit.com/r/<subs>/new.rss` —
rather than its API or a scraping service: no Reddit app, no OAuth refresh, no
per-account rate budget, no bill. One request returns the newest submissions
with their bodies whole.

| Variable | Default | Meaning |
|---|---|---|
| `REDDIT_INTERVAL` | `300` | seconds between polls — how late an order may arrive; under 150, two of the ~75s request slots `/add` shares, it reads as 150, with a warning |
| `REDDIT_LIMIT` | `100` | entries per page — 100 is Reddit's ceiling; under 50 it reads as 50, with a warning, since a smaller page only costs requests |
| `REDDIT_MAX_AGE` | `259200` | oldest post, in seconds, still read as new; has to stay under the 7-day claim retention |
| `REDDIT_USER_AGENT` | `tg-parser/0.1 (+…)` | Reddit throttles a faceless caller hardest; put your contact in it |
| `REDDIT_JOBS_DEPTH` | `86400` | how far back, in seconds, the narrow feed of job subreddits reads once an hour; `0` turns it off, and it can be no deeper than `REDDIT_MAX_AGE` |

Which subreddits are read is not configuration. They are added and removed from
the bot, exactly like Telegram chats — `/add r/forhire`, `/remove r/forhire` (or
its `reddit:forhire` key) — and kept in the `reddit_subs` table,
so a change takes effect at the next poll without a restart and survives one. A
fresh deployment reads nothing until the first `/add`, and says so at startup.

`/add` checks before it writes anything down: one request for
`/r/<name>/new.rss?limit=1`, with no retries and no redirects followed, since
Reddit sends a name nobody registered to its search page. A subreddit that does
not exist, is private, banned or quarantined is refused with the reason. One
Reddit would not answer about right then (a 429, the anti-bot wall, a timeout)
is not added either — the list is meant to be checked, not hopeful — but that
answer is "not now" (`registry.Later`), and `/add` asks again by itself: up to
three tries, 30s and then 60s apart, and only the last answer reaches the admin.
A single `/add` that has to wait says so first, and one still checking after
15s says that. The check and the poll's pages take turns on one slot and are
never less than 75s apart — production's anonymous budget answers 429 to
anything much closer than a minute, so a pasted list of a hundred takes hours.
A process that has just started counts its start as a request, since the one
before it may have asked seconds ago. A `Retry-After` too long for the poll's
own retries is remembered and sat out by whoever asks next. An `/add` check
queues for its turn behind a poll's page for up to three minutes — the rest of
that page's gap, the page, a gap of its own — so only a wait Reddit named turns
it away, at once and naming how long; a retry waits it out when it fits into
the retries left. The name has to be
Reddit-shaped (letters, digits and `_`, 2–21 characters), and the list stops at
300: every subreddit adds to how fast the one listing turns over. Measured on
2026-10-11: Reddit reads a URL of 300 names (3.3 KB) whole — r/AskReddit, put
300th, filled the first page — so the ceiling is about how deep the listing
reaches in hours, not about what Reddit accepts.

Several subreddits are one request, not one each: Reddit reads `a+b+c` in the
path as a multireddit and answers with the merged listing, so three subreddits
cost exactly what one does. Each post is still filed under the subreddit it was
found in — `Post.source` comes from the entry's own `category`, not from the
list asked for — so the per-feed statistics in `/stats` stay honest and a
subreddit that never produces an order can be dropped on evidence.

A subreddit has no cursor the way a Telegram chat does, and a quiet one's
hundred newest posts reach back months. So a post is read as new only if it was
written after its subreddit was added and within `REDDIT_MAX_AGE`: `/add` does
not replay a backlog of stale orders, every one of them billed, and a post that
old never outlives its own claim. A claim is kept seven days, and without the
age limit a slow subreddit's oldest entries came back as new orders a week
later. Skipped posts are counted once each as `stale`.

A page is a hundred entries: 44.9h back on the two busiest job subreddits, ~9h
on ten of them, ~30 min on 197 that included big general ones (r/ChatGPT,
r/programming; measured 2026-10-01). The 197 read on 2026-10-10 wrote ~69 posts
an hour, a page an hour and a half; `/status` shows the pace as it is. A poll does not stop at one. It keeps a mark in `reddit_read` —
when the last complete poll began — and turns pages, `?after=` the last entry
read, until the last ten entries it has read are covered, in a row: written
before the mark (less five minutes: a post is not in the listing the instant it
is written, and the listing is minutes out of order here and there) and either
already in the claim ledger or too old to read. Only then does it move the mark
to its own start. In a row, ten of them, and read rather than merely old,
because an entry hours out of place turns up at the top of a page now and then
— new to the ledger, read like any other, and no sign that the gap above it is
closed. A quiet poll is one page up to about 500 posts an hour across the list;
after a restart or a run of 429s it is as many as the gap takes, each one its
own request 75s after the one before.

Once an hour a poll reads on past the mark, to 1200 entries in all: twelve
pages, ~17h of 197 subreddits and 7–13h of 300, depending on how busy the new
ones are. A post that turns up in the listing below where polls stop is found
no other way: one a moderator approved hours after it was written, since Reddit
files it under when it was written, or one of a subreddit the merged listing
left out for a while. What a sweep finds, and any post written before the mark
that is read only now, is counted as `late` in `/stats reddit`. A post approved
later than the sweep reaches is not read, and nothing counts it; at 300
subreddits that line moves from ~17h to 7–13h. In the six days to 2026-10-10
the sweep found 2 orders written 7h or more before it ran, both in
r/ProgrammingJobs, which is what the narrow feed below is for.

Late approvals happen in the job-board subreddits: in the week to 2026-10-10,
29 of the 55 posts the reader missed were in r/B2BForHire, r/ForHireFreelance
and r/ProgrammingJobs, and the 37 subreddits with `forhire`, `hiring` or `jobs`
in the name gave 154 of the 215 Reddit orders at ~16 posts an hour. So those
are read a second time, on their own, half an hour off the sweep: the narrow
feed, the same `new.rss` with only their names in it, read down to
`REDDIT_JOBS_DEPTH` (a day, ~4 pages) once an hour. Which subreddits are in it
is the name, so one added with `/add` joins it by itself; they stay in the
merged listing too. Everything it reads goes through the same sink, so the
claim ledger drops what the merged listing read already; what is left was
written before the mark and missed, and is counted as `jobs_late`. It is a
safety net, not a reader: it has no mark and raises no alert, and a pass that
fails (a page that fails once, a listing that makes no sense) is counted as
`jobs_fail` and made again at the next poll, with nothing lost that the next
pass will not read; so is one that ends short of the depth with fewer than 500
entries read, an empty listing above all, since that is Reddit having a moment
rather than the end. A refusal (a `RedditFatal`, say every job subreddit gone
private) waits the hour instead. The pass is kept a quarter of an hour clear of
the merged sweep, so the two never queue up twenty minutes of pages between
two polls. It costs ~4 requests an hour of the ~48 there are.
`/status` shows when the last pass was and how far back it read, and `/list`
says which subreddits it covers.

A poll that does not get back to the mark leaves it where it was, and the next
poll reads the same stretch again from the top; the claim ledger keeps what is
read twice from being delivered twice. That covers a page that failed three
tries, a fatal half-way, a page that keeps repeating the listing above the
entry it was asked after (Reddit answers an id it never had with page one), an
entry with no id to turn the page at, a page with nothing on it that can be
dated, a listing that holds subreddits not on the list (a redirect to
r/popular: none of it is read), a first page whose newest entry is well older
than the newest one the last complete poll saw (a copy stuck in some cache),
and a wait Reddit named that is longer than the interval. A page shorter than
a hundred is not taken for the end — Reddit filters what it will not show after
it cuts the page — and an empty page after an entry is not taken at its word
either: Reddit answers an entry that has left the listing since (removed,
deleted) with an empty page, the same as the end, so the page is asked for
again after the entry above it, and the one above that. Past the real end it
brings back nothing new.

Down to the mark a poll reads as far as 3000 entries, thirty pages: a day or
so of 300 subreddits, 18–30h depending on how busy they are. Reddit itself
served 3000 entries of 299 subreddits, ~27h, without reaching an end
(2026-10-11; the thousand-entry floor it once had is gone), so the depth is
the bot's choice: an outage shorter than that costs nothing, and the catch-up
after it is ~40 minutes of pages. Where the listing does end, what it means
depends on where. Three covered entries at its very end — a listing that ends
just past the mark — or all of a first page of fewer than ten entries is
everything read. Five hundred entries in or deeper, or at the 3000, it is as
deep as the poll goes, and what lay between there and the mark is lost: the
admins get an alert with both times, so it can be read by hand, `gap` goes up
in `/stats reddit`, and the mark moves on, since nothing deeper is coming. So
does a post written after the mark that is older than `REDDIT_MAX_AGE` by now.
Anywhere else an end is Reddit having a moment, and the next poll reads from
the top: a full page followed by three empty answers is no reason to write off
what lies below it.

The first poll of this version, on a database with claims and no mark, starts
from the last Reddit claim (the version before read up to there, a page a poll)
and writes that mark before its first request, so a first poll that fails
half-way leaves the next one the mark rather than its own claims to stop on. A
fresh database starts from now. A mark ahead of the clock — a clock stepped
back — would make every claim look covered; the poll that finds one reads the
whole listing instead and puts the mark back on the clock. Never delete the row
by hand: the mark it would be rebuilt from is the last claim, and a poll that
failed half-way just made that. After rolling back to a version without the
mark and forward again, the first poll reads deep and may raise one false loss
alert; that is the safe price. A list emptied and filled again owes nothing: an
empty list moves the mark too.

A mark that stands still for an hour (or three intervals, if that is longer) —
every poll since failed, or none ran — is an alert of its own, once, with the
time of the last complete poll and the time by which polls have to be back for
the catch-up to read everything: the 3000 entries turned into hours at the pace
the last complete read hours deep saw (a sweep or a catch-up, 600 entries or
more; before the first one since the start it says it in entries), less the
few minutes a catch-up needs past the mark. When that time is gone already, it
says so, and how far back a poll started now would still read. It is checked before every page, since one
poll can take a while, and not on the first poll of this version, whose mark is
the version before's. `/status` shows how long ago the mark was (⚠️ past that
point) and, from the same pace, how many hours the sweep and the catch-up
reach; a complete poll after the alert says so.
Only a complete poll counts as a successful one there, and every poll that is
not complete is a `poll_fail`. Alerts go out after the mark is written, and one
that cannot be sent in a minute goes to the log whole.

A page that fails is asked again on its own turn, 75s and any wait Reddit named
later, up to three tries; the client itself does not retry, because a retry 30s
later inside Reddit's window is a 429 that turns into the anti-bot 403. A wait
Reddit names that is longer than 120s is left to the next poll. The client
reads Reddit's own `Retry-After` and, when it sends none, the
`x-ratelimit-reset` beside it — an anonymous budget answers `remaining: 0.0`
and `reset: 22` with no `Retry-After` anywhere. A 403 is read twice over:
Reddit's anti-bot wall answers one with an HTML page and clears like any
throttle, while a subreddit that is gone or private refuses in JSON, so the body
is what decides. Every other 4xx — a path Reddit will not serve, a `User-Agent`
it refuses — is not retried at all: it goes to the supervisor, which logs it and
backs off. The next poll still waits out `REDDIT_INTERVAL` counted from the
last one, so a restart after a fatal does not ask the same rejected question
every five seconds. A 200 whose body is not an Atom feed counts as a wait
rather than an answer; Reddit serves a block page with that status, and it
would otherwise read as a subreddit with nothing new in it, quietly and for
ever. An empty listing is not read as "nothing new" either: the mark stays.

Measured from the production host: six requests a minute apart, all 200, 100
entries each, ~1.4s per request. From a different address the same sequence
mixed 429s in with the 200s, which is what the backoff is for.

Checked and rejected: `search.rss?q=flair:Hiring` filters server-side and would
halve the entries, but flairs are per-subreddit vocabulary — r/slavelabour
spells the same thing `[TASK]` — and the query returns an empty feed, not an
error, for any subreddit without that flair. `new.rss` whole is the honest read.

On `r/forhire` the title carries the tag and the headline — `[Hiring] Django
dev for a 3-week build` — and plenty of posts say everything there, so it is
part of the text the models read. The Atom `content` is the selftext whole, not
a truncated preview; it arrives as HTML escaped twice, and the adapter takes
both passes off and drops the tags. Beyond that the selection is the same as
Telegram's — the same stage-1 classifier, the same strict gate, the same dedup
— so a `[For Hire]` post is rejected by the model as `self_promo`, not by a
filter here. If the stage-1 bill on those ever matters, a tag prefilter in the
adapter is the place for it.

## Hacker News

Two monthly threads, read through Algolia's HN search API
(`https://hn.algolia.com/api/v1`): public, no key, no account, and what HN's own
search runs on. Nothing reads the site itself.

| Key | Thread | Found by |
|---|---|---|
| `hiring` | "Ask HN: Who is hiring? (Month YYYY)" | the `whoishiring` account's stories |
| `freelancer` | "Ask HN: Freelancer? Seeking freelancer? (Month YYYY)" | the phrase, whoever posted it |

Measured on 2026-09-24: "Who is hiring?" carries ~250 top-level posts a month,
nearly all full-time, with 9–14 contract or part-time roles among them — that
is what it is read for. The freelancer thread lost its official poster in
November 2025; since then whoever gets there first posts it (twice, in
September 2026), it is a fifth of the size, and in 2026 it has carried at most
one client order a month among the "SEEKING WORK" ads. Expect a handful of cards
a month from HN, nearly all from "Who is hiring?". It costs ~36 requests an
hour — three a poll, against Algolia's 10 000 — and a stage-1 batch or two;
stage 2 sees only what stage 1 lets through.

| Variable | Default | Meaning |
|---|---|---|
| `HN_THREADS` | every thread in the list | which threads, by their key in `sources/hn/threads.py` — today `hiring freelancer` |
| `HN_INTERVAL` | `300` | seconds between polls — how late an order may arrive, nothing more |
| `HN_MAX_AGE` | `259200` | oldest comment, in seconds, still read as new; has to stay under the 7-day claim retention |

**The list of threads is code, the choice is configuration.** Each entry in
`THREADS` is a key (the feed is `hn:<key>`), a label, a title pattern, and an
author or a search phrase. A new monthly thread is one more entry there and its
key in `HN_THREADS` — the adapter names none of them, and the self-check holds
it to that. The title pattern has the last word: the search only narrows what
is asked, and a phrase search also finds every post *about* the thread
("Ask HN: 'Freelancer? Seeking freelancer?' threads gone?"). Threads are not
managed with `/add`: a monthly thread has no id until its month starts.

**Finding the threads.** At every poll, one search per thread for stories
within the last 40 days whose title matches — a new month's thread, the busiest
hours of the month, is read from the first poll after it is posted. The previous month's thread stays
on the list into the next month, for its stragglers; two stories in one month
are both read. A thread belongs to the month in its title — one posted late
on the 30th for the next month is the next month's — or, with no month in the
title, to the month it was posted in. From the 5th of a month on, a thread with
no story that month is logged, counted as `no_thread` and alerted to the admins
once a month: that is exactly how the freelancer thread went in November 2025,
and without it a thread nobody posts any more looks like a slow month. The
month it was alerted for is kept in the `hn_missing` table, so a deploy does
not alert again. A search that fails keeps what that thread found last time and
is tried again at the next poll: one broken search — a new entry whose query
Algolia refuses — stops no other thread being read, and is never taken for a
missing thread. Only the very first search, with nothing to fall back on, fails
the poll.

**Reading them.** One request per poll for every thread at once — Algolia ORs
`comment,(story_1,story_2)` — for comments newer than where the last read
started, less twelve hours: Algolia indexes a comment some time after it is
posted, and without the overlap one indexed late would fall behind the cursor
for good. The repeats are the claim ledger's to drop, and the cursor only moves
once the whole answer has been handed over, so a poll that dies halfway is read
again from where it started. A thread no read has covered yet —
a new month's, or any of them after a restart — is read back to `HN_MAX_AGE`
once, and never further: switching the source on mid-month does not replay the
month as orders. Only top-level comments become posts; replies and anything HN
took down (`[flagged]`, `[dead]`, `[deleted]`) are skipped. A search answers
with 1000 hits at most and will not page past them, so a bigger answer is read
by moving the upper bound of `created_at_i` down to the oldest hit and asking
again.

Each post is the comment as text — paragraphs kept, every link replaced by its
full `href` (HN cuts the visible text of a long URL short, and that is where the
application form is) — with the thread's title as its `about`, so stage 2
knows it is reading a hiring thread. The link on the card is the
comment itself. HN has no private messages: the author on the card is a handle,
and the post says how to reach them. Cards and drafts come out in English, like
any order written in English.

408, 429, 5xx, timeouts, dropped connections and a 200 that is not a search
response (`notjson`, rather than an empty month) are retried twice, honouring
`Retry-After`; if they still fail, the poll waits for the next interval. Any
other 4xx goes to the supervisor. Every failed attempt is counted in
`/stats hn`.

To see what the source would read before switching it on — or after, to check
the title patterns against a new month — dump the real threads, read-only, and
replay them through the pipeline. The replay needs the provider key from
`.env`, and is safe with it sourced: `replay.py` always writes into `replay.db`
(or `REPLAY_DB`) with `DRY_RUN` on, whatever `.env` says.

```bash
uv run python scripts/hnprobe.py -m 3 --show -o hn.jsonl
set -a && . ./.env && set +a && uv run python scripts/replay.py run hn.jsonl
```

## Commands

| Command | Where | Who | Effect |
|---|---|---|---|
| `/start`, `/stop` | DM | anyone | subscribe / unsubscribe your DM |
| `/help` | anywhere | anyone | what the bot does, plus the admin list if you are one |
| `/status` | anywhere | admin | are the sources and the models alive, what is the queue, what is configured |
| `/llm [days]` | anywhere | admin | every model of every chain: answering, paused and until when, the reserve, the providers, and who answered how much |
| `/logs [service] [n]` | anywhere | admin | the last log lines, filtered by service |
| `/mail [n]` | anywhere | admin | the last letters the mailbox reader handled |
| `/last [n]` | anywhere | admin | redraw the newest order cards |
| `/bind [orders\|vacancies]`, `/unbind` | inside the target topic | admin | post orders into this group topic — or, with `vacancies`, staff vacancies instead |
| `/add <@chat\|r/sub> …` | anywhere | admin | monitor a Telegram chat, channel, `t.me/+hash` invite, or a subreddit; several at once separated by spaces, commas or newlines |
| `/remove <@chat\|id\|r/sub>` | anywhere | admin | stop monitoring it |
| `/block <key\|id\|handle> …` | anywhere | admin | block an author who has no card to press «Блок» on, if the journal saw them post: by the key `/blocked` prints, a Telegram id, an `@username`, a `u/name` or a forum or HN handle; several at once separated by commas or newlines — or spaces, between entries marked with `@`, `u/` or a key — blocked all together or not at all |
| `/blocked` | anywhere | admin | every blocked author, from «Блок» or `/block`: name, key, who blocked and when |
| `/unblock <key\|name>` | anywhere | admin | lift a block, by the key `/blocked` prints, by the name (`@` and case do not matter) or by the id |
| `/list [telegram\|reddit\|hn\|mail]` | anywhere | admin | one message per platform — its icon on the heading (`💬` Telegram, `👽` Reddit, `🟧` Hacker News, `📬` forum mail) — with its feeds and ids, then topics and subscriber count; with a name, that platform alone. A list past 200 lines, a full one of 300 subreddits, comes in parts marked `1/2`, `2/2`, since a rich message takes 500 blocks and a line is two |
| `/stats [days] [telegram\|reddit\|hn\|mail\|key\|дни]` | anywhere | admin | the totals, then one report per platform; with a name, that platform alone |
| ✍️ button on a card | anywhere | anyone | the drafted reply, sent to your own DM |
| 📨 «Отписал» on a card | anywhere | anyone | mark that you wrote to the client: every copy of the card shows who and when, and `/stats` counts it; tap again to take it back (yours, or anyone's if you are an admin) |
| 🚫 «Блок» on a card | anywhere | admin | the author is a bot: nothing they post on that platform is read from now on, and every card of theirs says who blocked them; «🔓 Разблокировать» lifts it |
| 📄 «исходный текст» on a card | anywhere | anyone | the message the order was read from, whole, in your DM (a signed `/start text_<id>_<sig>`, which subscribes nobody) |

The list is published to Telegram's own command menu at startup
(`set_my_commands`), in three scopes: everyone in a DM sees the public
commands, a group sees `/help`, and each id in `ADMIN_IDS` gets the full list
in their own chat — so the admin commands are never advertised to a group.
An admin who has never written to the bot has no chat to scope to; they get no
menu until they do, which is the same reason alerts cannot reach them either.

`/bind` reads `chat_id` and `message_thread_id` off the message it is sent in,
so there are no ids to look up by hand. In a group without topics it binds the
group itself. It posts a probe first and only writes the binding down if that
went through: "Привязано" means "checked", not "noted". A topic carries one
feed: `/bind vacancies` in an orders topic moves it to vacancies, and plain
`/bind` moves it back; the answer says which feed stops arriving there.

`/add` and `/remove` go to whichever source the argument belongs to: `r/…`,
`/r/…`, a reddit URL or a `reddit:` key is Reddit's, anything else is a
Telegram chat. The mailbox has no commands — its forums are rules for reading
their letters, which live in code, not names — and a bare `/add` says so.

A pasted list goes to `/add` in one go: each reference is added in turn,
`ADD_GAP` (5s) apart so a dozen lookups or joins do not land in the same second,
and the answers come back as one report, a reference that failed included. A
reference whose source answered "not now" — Reddit throttling the check, the
Telegram reader reconnecting — is tried again before the list moves on
(`ADD_TRIES`, pauses of `ADD_RETRY_GAP` 30s and then 60s), so a report comes
back later but with nothing left to re-type by hand. The report arrives ten references at a time: a hundred subreddits take
hours, and a restart in the middle would otherwise take the whole report with
it, and a part that cannot be sent does not stop the references after it.
Pasting the list again after a restart is cheap — what is already on it answers
"уже в списке" without a request. Once one reference
used up its tries the trouble is lasting, and the ones after it get a single try
each until one of them goes through.

A non-admin running an admin command gets told so. It used to be a bare
`return`, which from the other side is indistinguishable from a typo.

## Is it running

`/status` is the command that replaces ssh for the usual questions. Like
`/llm`, `/list`, `/blocked`, `/mail` and `/help` it is a rich message
(`sendRichMessage` with rich HTML): headings, lists whose lines keep their
indent when they wrap on a phone, a collapsed block for what changes once a
month. On top, highlighted, `DRY_RUN` and any secret that is not set — the two
settings that look exactly like a quiet day. Then:

* one line per source — 🟢 running, 🔴 crashed and not back yet, 🟡 never
  reported a cycle — with how long ago its last successful cycle was and,
  under it, how many times it has been restarted and how long it has been up
  since (only once it has been: before that it is the process's uptime), and
  the last error. Then, what the source says about itself: Reddit how many
  subreddits it reads, how long ago everything was read up to (⚠️ past the
  hour that is alerted), how many hours back the hourly sweep and a catch-up
  reach at the pace of the last deep read, the narrow feed (how many
  subreddits, its last pass, how far back it read, what it found today) and
  today's polls, pages and new posts; Hacker News
  whether this month's thread was found for each of `HN_THREADS` (⚠️ from the
  5th when it was not) and today's polls and new posts; the mailbox when
  the last letter came, how long the last topic took from the forum's outbox to
  a card, and today's cycles. What is wrong — posts lost, the listing read
  only up to too long ago, failed polls or cycles with their errors by kind —
  comes first, a line each, marked ⚠️, and only when it happened;
* process uptime and pipeline queue depth;
* per model chain — roles on the same chain share it — how many of its models
  answer: 🟢 all of them, 🟡 some, 🔴 only the paid reserve or none; then every
  model that is not answering, once, with what is wrong: 🟡 failing, ⏸ paused
  (calls go to the next one) or ⛔ gone until someone fixes the key or
  `MODEL_*`. The chains model by model are `/llm`'s;
* the bindings and subscriptions;
* collapsed, the configuration that decides what you see: `SOURCES`, `DRY_RUN` (a bot that
  works perfectly and sends nothing looks exactly like a quiet day), reply
  tiers, drop reasons, recap hour, and whether each secret is set — the bot
  token and every provider key a chain uses — never its value.

`/llm [days]` is the same about the models, in full: each chain model by
model under its short name (`kimi-k3 · nim`), the reserve marked, and whether
it was switched out of JSON mode; then, once per model however many chains it
is in, the ones with something wrong, under the whole link `MODEL_*` takes:
when a paused one is asked again and when its provider said its limit resets,
its failures in a row and the last error; then a table of who answered how
much over the period, with the tokens and the reserve's share; then,
collapsed, each provider in use with its URL, whether its key is set and its
timeout.

The heartbeat behind it is `registry.beat(name)`, called at the end of a cycle
the source already runs: the reddit poll, the HN poll, the mailbox cycle, the
Telegram poll and sweep loops. No extra request to anyone, and no change to any interval.
`registry.supervise` records the crashes and, after two in a row, alerts the
admins directly — otherwise `/status` only answers when somebody thinks to ask,
and nobody asks until the orders have already stopped. A run counts as
recovered only when it lasted a minute *and* got a clean cycle in: a polling
source waits out its interval before its first request, so one that fails that
request every time used to look long-lived, and was never alerted about.

The state is in memory: "restarts since this process started" is the number an
operator wants, and it means nothing across a restart of the service anyway.

`/logs [service] [n]` reads a ring buffer of the last 300 records, installed by
`logs.setup()` next to stdout. Logger names are already per service, so the
filter is the name: `/logs reddit`, `/logs mail`, `/logs pipeline`, `/logs llm`.
Tracebacks are collapsed to one line each — the exception type and message,
which is what identifies the failure; the frames stay in journald.

Every source writes the same shape, so the tail reads the same whichever one
wrote it: **the logger name is the prefix** and the message never repeats it;
**one summary line per cycle with counts** (`5 new of 100 fetched`, `12
letter(s): 9 reply, 2 sent, 1 self_promo`) and only when the cycle found
something, because "alive but quiet" is what `/status` answers; **one line per
delivered order**, with its id, feed and tier; and **a warning names what to
change** — the setting, the feed or the command that fixes it. Nothing carries a
token, a session or a letter's body. The rules are in `core/logs.py`, next to
the buffer they keep readable.

Between them the log answers the three questions `/status` cannot: what stage 2
threw a message away for, what it kept and filed as an order, and whether the
card reached anybody at all — a card that reaches no destination says so, and
names `/bind`.

`/mail [n]` prints the mailbox reader's own journal (`mail_log`): the topic
title — or what the letter was rejected as — then time, forum and sender. It reads
the database and never the mailbox — a command that opened its own IMAP
connection would add logins and fetches outside the schedule, and `imaplib` is
not thread-safe next to the poll loop. Only letters from a watched forum are
journalled, and the table is capped at the last 200 rows: letters are personal
data, and this is a recent-history view rather than an archive.

Cards can also be brought back: `/last [n]` redraws the newest orders still in
the database, with their buttons and their «Отписал» marks, so a card that
scrolled out of a busy feed does not have to be hunted for in the chat history.
An order the score kept from every chat is among them, marked
`🙈 Не доставлено` with why: the one place to see what the minimum keeps out.

## Stats and the daily recap

Every post is counted per source, per day, per stage, in the `stats` table.
The key is the feed — `telegram:-1001234567890`, `reddit:forhire` — so two
platforms sit in one report and each chat still keeps its own row:

| Metric | Meaning |
|---|---|
| `letters` | mail only: every letter from that forum, before the header filter |
| `jobs` | LinkedIn alerts only: the job blocks in that alert's letters, before they are merged into roles |
| `seen` | claimed off the source and queued |
| `cheap` → `passed` | went through the stage-1 classifier / survived it |
| `smart` | got a verdict from stage 2 on the expensive model |
| `orders` | became a new tier-A order |
| `maybe` | became a new tier-B card (DMs only) |
| `vacancies` | became a new tier-V card: a staff vacancy, to the vacancies' topics only |
| `hidden` | of `orders`, `maybe` and `vacancies`, the ones stored and sent nowhere: a score under `SCORE_MIN`, or a vacancy that failed its check (see [Order scoring](#order-scoring)) |
| `empty` | stage 2 filled in no title, stack or description, so the card was made of the post's own text; also counted as the card or duplicate it became (see [The strict gate](#the-strict-gate)) |
| `replies` | got a drafted reply to the client |
| `pitched` | somebody pressed «Отписал» on it — filed on the day the order arrived, not the day of the tap, and taken back if the mark is |
| `dupes` | collapsed into an order already seen — reposted, or found elsewhere |
| `blocked` | its author was blocked with «Блок» or `/block`: never read — stopped at the sink, or dropped on its way through the pipeline if it was queued before the block |
| `dropped` | stage 2 found no offer of work at all |
| `unparsed` | stage 2 struck out on it: its request kept failing while the model answered others (still queued, tried every 6 h) |
| `failed` | was an order, and the card never reached a destination: a card the score or the check could not be had for, sent to private chats only, with nobody there (see [Order scoring](#order-scoring)); before that, only the mailbox's old direct path counted this |
| `rej:<reason>` | why it was refused — stage 2's reason, the mailbox's header verdict, or `title_only` for a staff vacancy that is only a title; a vacancy delivered to its own feed is `vacancies`, not `rej:vacancy` |

`failed` is deliberately not `dropped`: those above it were never orders, this
one was and was lost on the way out, and counting the two together is how an
outage hides inside a healthy-looking "мимо" column. `unparsed` is kept apart
for the same reason: nobody knows whether those were orders.

Stage 1 batches messages from *different* sources — different platforms,
even — into one request, so the cheap model is billed per request but counted
per message; per-source request counts would be meaningless. The gap between `cheap` and `passed` is what the batching
saves; the gap between `smart` and `orders` is what the classifier lets through
by design, since it is tuned for recall.

Some numbers belong to a platform and to none of its feeds: a Reddit poll
covers every subreddit at once, and a failed IMAP login is no forum's. Those go
into the same table under the bare platform name — `reddit`, `mail`, no colon —
through `store.bump_platform`, and every per-feed report leaves them out:

| Platform | Metric | Meaning |
|---|---|---|
| `reddit` | `poll`, `poll_fail`, `pages` | polls made, the ones that stopped short of the mark (whatever stopped them), and pages read |
| `reddit` | `err:<kind>` | every failed request by what it was — `429`, `antibot`, `5xx`, `timeout`, `net`, `notfeed`, `redirect`, `fatal` — retries and `/add` checks included |
| `reddit` | `fetched`, `fresh`, `stale` | entries received, new posts queued, posts too old to be new |
| `reddit` | `gap` | a complete poll that lost posts: the end of the listing or the 3000-entry catch-up reached before the mark, or posts past `REDDIT_MAX_AGE` written after it; alerted every time, with the times |
| `reddit` | `late` | posts written before the mark that were read only now — out of place in the listing, or found by the hourly sweep below where polls stop |
| `reddit` | `jobs_pass`, `jobs_fail`, `jobs_late` | the narrow feed's hourly passes, the ones that stopped short (made again at the next poll), and the posts it found that the merged listing had missed |
| `reddit` | `short` | before paging: a listing that turned over faster than it was read; kept for the days before |
| `hn` | `poll`, `poll_fail` | polls made, and the ones that came back with nothing |
| `hn` | `err:<kind>` | every failed request by what it was — `429`, `5xx`, `timeout`, `net`, `notjson`, `fatal` — retries included |
| `hn` | `fetched`, `fresh` | comments received, replies included, and new posts queued |
| `hn` | `no_thread` | a thread in `HN_THREADS` with no story this month by the 5th; alerted once a month |
| `mail` | `cycle`, `cycle_fail`, `err:imap`, `err:other` | mailbox cycles, and why the failed ones failed |
| `mail` | `letters`, `foreign`, `li_off` | every letter handled, the ones from no watched forum, and LinkedIn alerts left unread by `MAIL_LINKEDIN=0` |

The models are counted the same way, under the process-wide key: an answer
per model (`llm:<model>`, spelled as `MODEL_*` spells it), its tokens
(`llm-tok:<model>`), and `llm-reserve`, the answers the last model of a chain
gave. They are a request billed, not a post read — stage 1 answers for twenty
posts at once — and the report shows them as one line, "Модели: nim:… 700
(1.2M ток.) · openrouter:… 37 · резерв 37 из 737 (5 %)": whether the free
models are carrying the load is the question it answers.

`/stats` reports today by default, `/stats 7` the last seven days. The first
message is the totals: with more than one platform in the period, a row per
platform — feeds, read, orders, doubtful, written to, duplicates — so the recap compares
them at a glance, then the top stack and the reject buckets. After it comes one
message per platform, in `SOURCES` order, each with every feed of that platform
in its own row. It used to be one table of 25 rows shared between platforms,
which at twenty chats and fifty subreddits showed half of neither. Three other
shapes answer the questions one table cannot:

* `/stats telegram`, `/stats reddit`, `/stats hn`, `/stats mail` — that
  platform's message alone, in columns that fit it. Feeds whose orders somebody
  wrote to («Отписали») come first, then the ones with the most orders. A chat, a subreddit or an
  HN thread shows what the filter let through; a forum shows letters, first
  posts, cards and how many were 🎯
  ours, and has no "doubtful" column to leave at zero. Under the table go the
  platform's own counters above and the reject buckets; `/stats 7 reddit` adds
  the day rows;

* `/stats <key>` — one feed, with every counter above rather than the five the
  table has columns for, plus its own reject buckets and a day-by-day table.
  The argument matches a source key or a readable name, so `/stats reddit:` —
  with the colon — gives every subreddit its own card;
* `/stats 7 дни` — one row per day across all feeds. A weekly sum hides the day
  a source died, because the days it was alive cover for it.

A platform's table stops at 300 rows — every subreddit Reddit's cap allows —
and says how many it left out past that; the plain-text fallback, when the rich
table is refused, is paged rather than cut. A range
longer than the order retention window says so in the footer — the counters go
back further than the orders the top-stack line is computed from.

The same
report is pushed to every DM subscriber at `RECAP_HOUR` in `RECAP_TZ`, covering
the previous full day. Bound group topics never receive it — they are order
feeds, and a daily report there is noise for everyone but the admin. The send is
claimed atomically per day, so restarting inside the recap hour cannot resend it.

Counters are keyed by day and never pruned (a handful of rows per source per day),
unlike `seen`, `orders` and `deliveries`, which `prune_seen` drops after a week
— or after `DEDUP_WINDOW`, if that is set longer, because dedup cannot match
against an order that is no longer there. That horizon also means the top-stack
line in a long `/stats` range only reflects orders still on disk.

Each message of the report is sent with `sendRichMessage`: a heading, the
totals — the funnel in one line, what stayed out of the feeds by design
(the score's minimum, reposts, blocked authors, the drop gate) in the next, and what may have been
lost (no verdict, not delivered) marked ⚠️ in a third, when there is any — the tables,
the reject reasons and the platform's own counters as two-column tables, the
models collapsed under their total, and a footer. If the server rejects it,
delivery falls back to plain text with the same numbers; so does every rich
command, its lines recovered from the tags.

## The strict gate

Stage 2 sees one message with its context on the expensive model, so it is where
the criteria belong. It returns two extra fields:

* `reject` — the first criterion the message fails, or null:

  | Reason | What it catches |
  |---|---|
  | `not_dev` | SMM, ads, copywriting, SEO, mass-mailing, standalone/presentation design, marketplace managers, support — but building an automation *for* any of those (n8n, Make, Zapier) is development |
  | `ad` | course or channel promos, service offers, affiliate posts, and mass recruiting for AI-training, data-annotation or "remote tasks" platforms, whatever role it names |
  | `self_promo` | a freelancer or studio advertising themselves, or a CV |
  | `digest` | several unrelated openings from different employers or clients in one post — not one order. One company hiring for several roles is not a digest |
  | `no_task` | money and urgency but no stated kind of work: the classic bait. A post that names the IT role or the technology it hires for is not bait however short it is |
  | `vacancy` | a hire onto the client's own staff — an open-ended salaried position, full-time or part-time, office or remote — even for a developer. Work for a set term or result (a project, N months, hourly or fixed-price, a contract, ГПХ, B2B, outstaffing) is an order whatever else it says, and when unsure it is an order. Last on purpose: it is the one reason delivered, so a digest of openings, a recruiter's ad or bait dressed as a job takes its own reason first |

* `dev_evidence` — a fragment copied verbatim out of the message that names the
  thing to build or the stack to build it with.

`is_order: false` means nobody is offering work at all, and the post ends
there — unless the same answer names a reason. The prompt keeps `is_order`
true for anything that fails the criteria, so a reason is the model saying it
did see an offer of work, and the reason is what counts: a vacancy answered
`false` and `vacancy` at once still gets its card. A verbatim quote with no
reason does not count the same way — a question names the technology it asks
about too.

Chatter, news, a question or a CV is nobody offering work. A business owner
asking whom to hire, or which agency or freelancer to pick, to build or fix
their own site, app or bot is not that kind of question. Stage 1 says yes to it
as a client with a task, and stage 2 sets `is_order` true for an owner asking
how or whom to hire to build their own product, so it is judged by the reasons
like any other offer of work. Stage 1 also lets through a request that bundles
SEO or marketing with building or rebuilding the site, for the build; stage 2
then weighs it like any other.

An answer with no title, stack and description — a Hacker News post that
hires for several roles, or a LinkedIn contract that is only a role, a company
and a place, reads that way to some models — is still delivered: the card's
title is the post's first line with a word in it (cut at 100 characters), and
its description is the post itself (a LinkedIn contract's card adds the note
in [LinkedIn job alerts](#linkedin-job-alerts-by-mail)). Such a card
is folded only by the hash of its text, never by the fuzzy pass: three lines
of a listing are mostly its role, and two employers hiring for one role would
read to it as one repost. `/stats` counts these `empty`, so a prompt that quietly
stops filling the fields shows up there; they used to be dropped, and counted
as `rej:vacancy`, which read as the gate working.

A card reaches tier A only when `reject` is null **and** the quote is found in
the text the model was actually shown. That second half is the part a model
cannot fake: an ad for WhatsApp-blasting work has no buildable deliverable to
cite, so it lands in tier B however confidently it was written.

Reasons in `DROP_REASONS` (default: all but `vacancy`) end delivery there —
the counter still moves, no card is sent. Set the variable to nothing to
deliver every reject as tier B, and `vacancy` as tier V (but for a vacancy that
is only a title, below). What is left in tier B by default is a card with
no reject and no verbatim quote.

`vacancy` is tier V instead: a staff role in IT — full-time, part-time, office
or remote — is not work the team takes as it stands, but an employer looking
for one is a client to offer a contractor. Its card opens with
«💼 Вакансия» and goes to the topics bound with `/bind vacancies`, never to the
orders' feed or a DM. It gets no score — the profile reads a staff role as 1/5
— and no draft, but a check of its own before the card goes out (see
[Order scoring](#order-scoring)): a vacancy that is not remote, not in our
stack or closed to Ukraine and Czechia reaches nobody. With no such topic bound it is stored and counted and goes
nowhere: `/status` says so, and the admins get a DM about it once a day. Putting `vacancy` back in `DROP_REASONS` turns
what stage 1's prompt says of vacancies back to what it was — always no — so
stage 2 is not billed for them either. Dedup keeps to one side
of that line: a vacancy repeats only a vacancy and an order only an order, since
a repost folded into the other feed's card is one its own feed never sees.

A vacancy whose post is only a title, a company and a place (`Post.title_only`:
a LinkedIn alert's listing, see [LinkedIn job alerts](#linkedin-job-alerts-by-mail))
is not delivered at all. Its card would say who hires and for what role and
nothing of the work: the letter has no description, and linkedin.com is not
read. From 5 to 10 October, LinkedIn's first days, that was 211 of the 217
cards its alerts made (46 to 63 on each full day), a digest's six at a time,
and the description stage 2 wrote for them was the title again or a guess.
`pipeline.stage_2_outcome` rejects it as `title_only`: counted in
`rej:title_only` («вакансия без описания: только должность и компания»),
journalled as `rejected` with stage 2's own answer beside it. (With `vacancy`
in `DROP_REASONS` it is dropped as `vacancy`, like any other.) Both stages are
still asked about it, since stage 2 is what tells a vacancy from a contract:
the drop saves the topic, not the model calls.

A vacancy hired in Russia or Belarus is not one the team offers a contractor
to: it goes to private chats only, the way tier B does, and its card says why —
«💼 Вакансия · РФ», «· Беларусь», or «· в рублях». Stage 2 names the country of
the job market in `country` (the office, the labour law, the currency, the
citizenship asked for — never the language of the post); a salary in rubles in
`budget` decides only when it names no country. The countries are
`llm.PRIVATE_MARKETS`. Kazakhstan and orders from any country are not touched.
With nobody subscribed in private such a card is stored and goes nowhere, and
the admins get a DM about it once a day.

## Models and providers

A provider is any OpenAI-compatible endpoint: `<NAME>_BASE_URL`,
`<NAME>_API_KEY` and `<NAME>_TIMEOUT`. Any name works once both its base URL and
its key are set — both, so a stray `ANTHROPIC_BASE_URL` another tool exported
does not make `anthropic:` a provider — and three need only the key:

| Name | Base URL | Key | Timeout |
|---|---|---|---|
| `nim` | `https://integrate.api.nvidia.com/v1` (NVIDIA NIM, free models) | `NIM_API_KEY` | `NIM_TIMEOUT`, 40 s |
| `openrouter` | `https://openrouter.ai/api/v1` | `OPENROUTER_API_KEY` | `OPENROUTER_TIMEOUT`, `LLM_TIMEOUT` |
| `llm` | `LLM_BASE_URL` | `LLM_API_KEY` | `LLM_TIMEOUT`, 120 s |

Each `MODEL_*` is a chain of `provider:model` words, most preferred first:

```
MODEL_CHEAP=nim:<free model> openrouter:<free model>:free openrouter:openai/gpt-4o-mini
MODEL_SMART=nim:<free model> openrouter:<free model>:free openrouter:openai/gpt-4o
```

**The last model is the reserve** — the stable, paid one. A word with no known
provider in front is a model on `LLM_BASE_URL`, so a single bare name is exactly
what it always was, and a model's own colon (`qwen/qwen3.8-27b:free`) is never
read as a provider. A key is required for every provider a running chain uses,
and nothing else: a chain with no model, a model after `nim:` missing, or one
model twice stops the start. So does a word that was surely meant for a
provider that does not exist — `groq:…` with only one of `GROQ_BASE_URL` and
`GROQ_API_KEY` set, or a typo like `nmi:org/model` — which would otherwise go to
`LLM_BASE_URL` as a model name and fail there on every call. A local tag like
`llama3:8b` is still a model, and `llm:nim:x` asks for one called `nim:x` on
purpose.

A call goes to the first model in the chain that can take it:

* **A free model that fails is gone around at once.** A 429, a 5xx, a
  timeout, a dropped connection, a 401/403 or a 404 from it, and the same call
  goes to the next model in the same second. The one that failed is paused for
  everybody the way a lone model always was — its `Retry-After` or reset, or
  `LLM_RETRY_MIN` doubling to `LLM_RETRY_MAX` — so while it rests nobody asks it,
  and nothing waits: the next one takes the traffic. Once it is due, one call
  goes to see whether it is back, and the others go on to the next model
  rather than line up behind that probe. When it answers, the traffic is its
  again.
* **A free model that is up and refuses everything** — one that takes no
  system role, or never answers in JSON — is set aside after three such
  requests in a row, like a model that is down: paused, shown in `/status`,
  probed at the same pace, and counted towards the stretch on the reserve
  below. Otherwise the reserve would pay for every call and nobody would hear.
* **Two free models in front of the reserve** share the load that way on their
  own: while the first rests after a 429, the second carries it, and the paid
  model is asked only when both are out.
* **A refusal of one request** — a 400, a context too long, a moderation 403 —
  sends that request to the next model and pauses nobody; if the next is on a
  short pause, the request waits for one try of it rather than give up. **An
  answer with no JSON** sends the retry to the next model too: at temperature 0
  a model that could not do it once will not the second time.
* **A retired model** — NIM answers 410 for one, before it even looks at the
  key — is rested for `LLM_RETRY_MAX` at once, and the admins hear about it
  right away, as they do about a 401 or 404 on a model the chain went around:
  none of those pass by themselves.
* **Every model down** — the free ones limited and the reserve out of credits —
  and the chain behaves as a lone model does below: the call waits, the posts
  wait in the queue, and the admins hear that none of the models answers. A
  waiting call goes to whichever model is back first: the reserve's credits
  topped up while the free model is still limited is enough.

Some NIM models refuse `response_format` with a 400; such a model is asked
again without it, and from then on never with. A reasoning model's
`<think>…</think>` is cut before the answer is read.

The score, the vacancy check and the draft are waited for, `SCORE_TIMEOUT` and
`REPLY_TIMEOUT`, and for them the chain is raced rather than walked: a model
that has not answered in `LLM_HEDGE_AFTER` seconds (5) is left to go on, the
next one is asked as well, and the first answer that reads wins — the calls
still out are called off, which pauses nobody. The same score takes a free NIM
model three seconds in the morning and a minute in the evening: asked one at a
time, the first model to hang spent the whole budget while the next, idle,
would have answered in four, and cutting each short instead would lose the
slow ones that work. An answer with no JSON in a race is one more refusal; the
models still thinking go on. Half of the budget is kept for the reserve: it
joins the race the moment the free half is over, and before that only once no
free model is left with the request. A reserve that is down — out of credits,
say — keeps nothing, and the free models have the whole budget.
`LLM_HEDGE_AFTER=0` asks one model at a time, as before: a free one is then cut
short at half the budget, and that time-out only sends the call on — it does
not pause the model.

**What it costs.** While the reserve alone answers — every model in front of it
down — for longer than `LLM_FALLBACK_ALERT_AFTER` (30 minutes), the admins get
one 🟡 message: the free models are out, and this is being billed. One more
when a free model answers again. Put a spending limit on the OpenRouter key as
well: over it, OpenRouter answers 403, and the chain waits instead of paying.
`/stats`, the recap and `/llm` show the reserve's share of the answers. A race
spends free requests: one score can be out with every free model at once, and
a provider counts the calls called off against its limits all the same.

## When the provider dies

Nothing is lost to it. A post is claimed and written to the `pending` table in
one transaction the moment a source hands it over, and it leaves that table
only with a verdict, or with its card sent. The table is the queue: a restart
reads whatever is left in it — a post stage 1 already let through goes
straight to stage 2, and one that had already become an order gets its card
finished, skipping any chat that already has it. A source never waits on the
models to hand a post over.

Everything below is about a model with nothing left behind it: a lone model,
or the last of a chain whose others are down too. A model with another behind
it is gone around instead (see [models and providers](#models-and-providers)).

**An account-wide outage is waited out.** A rate limit (429), no credits
(402), a dead key (401), a key or budget over its limit (a 403 without
moderation metadata) or a retired model (410) pauses the calls to that model
instead of failing them.
The pause is per model, because limits are: a free model's daily cap does not
hold up the paid one the score runs on. One call at a time goes out to see
whether it is back, `LLM_RETRY_MIN` seconds later (default 15), doubling up to
`LLM_RETRY_MAX` (default 600). When the provider names its reset —
`Retry-After`, or OpenRouter's `X-RateLimit-Reset` in the error body — that
moment is waited out instead, but the model is still asked every
`LLM_RETRY_MAX` seconds, so credits bought mid-way are picked up within
minutes. New posts keep arriving and wait in the queue; once the model
answers, the backlog is read oldest first.

**Anything else sets the post aside, and evidence decides whose fault it
was.** A 5xx, 404, 408, a timeout or a dropped connection (after three in a
row), a refusal such as a 400 or a moderation 403, an answer with no JSON,
an empty answer, or an object without the keys asked for — none of them is a
verdict. The post goes back to the queue with a `not_before`, and its
stage-2 slot is free for the others meanwhile. What happens next depends on
whether the same model answered other posts since this one last failed:

* **Nobody was answered:** the model is down, whatever the error said. Nothing
  counts against the post; it is tried again in `LLM_RETRY_MIN`, doubling to
  `LLM_RETRY_MAX`, for as long as that lasts.
* **Others were answered:** it is this post — a strike. After three, a post
  still at stage 1 goes to stage 2 on its own, like any batch stage 1 cannot
  read; a post at stage 2 is counted `unparsed`, logged with its link, and
  from then on tried every 6 hours, because on a bad day a provider fails at
  random and a post that was only unlucky still gets read.

A card Telegram would not take is set aside the same way and sent on the next
try. The only place a queued post is ever given up is the retention sweep, a
week after it arrived, with an error in the log. Stage 1 also keeps its old
fallback: a batch whose answer is refused or unreadable three times goes
through to stage 2 whole. The draft, the score and the vacancy check give up
after `LLM_JSON_ATTEMPTS`, as before: a card is waiting on them, and goes out
without them — without its score or its check, to private chats only.

A single request may take `LLM_TIMEOUT` seconds (default 120), or its
provider's own `<NAME>_TIMEOUT`; the SDK's own retries are off, so the rules
above are the only ones. `/status` shows, per model, whether it is failing or
paused, and the queue depth; `/llm` the details.

After `LLM_ALERT_AFTER` consecutive failed requests to a model (default 3) the
admins get a DM with the error text, the model, what happens meanwhile — the
posts wait, or the cards go out without a score and a draft, and so only to
private chats — how many posts
are queued and, when the provider said, when its limit resets. On a chain it
comes only when no model of it is left to answer, and names each of them with
its last error. It is repeated every `LLM_ALERT_EVERY` seconds (default 1800)
while it lasts, and once more when a model of it answers again. A chain that
goes out again within `LLM_ALERT_EVERY` of its last alert — a free model
flapping in front of a reserve that is down all day — is not a new one. Alerts never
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
through to the fuzzy passes. Reddit closes every post in its feed with
"submitted by /u/… to r/… [link] [comments]", the one line that differs when
the same post goes up in several subreddits; the reader cuts it off
(`rss.unsigned`), so the copies hash as one and are folded before stage 2.
A crosspost made with Reddit's own button can arrive with no body, only its
title, and the hash does not match that to the original.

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

A new order also gets a first message to the client, written to one template,
`llm.REPLY_TEMPLATE`:

```
Hi <name>! I'm Artem from Nightloom Development, a team of four developers. <a detail from their post: where that usually breaks or how we would build it, 1–2 sentences>
<optional: one real project on the topic, in a sentence> <a figure if the post asks for a price; otherwise: The first piece is fixed-price, so you can judge the work before the rest.>
<one question answered in one line>

Artem · nightloom-dev.com
```

Text outside the angle brackets goes out word for word; `llm.REPLY_PROMPT` says
how each slot is filled from the order:

| Slot | Filled with |
|---|---|
| name | the client's first name from the post or its author; `Hi there!` when there is none |
| detail | one concrete thing from the post, in the client's words, and where that kind of thing breaks or how we would build it |
| real project | a `portfolio.md` case close to the order, in one sentence — or nothing, rather than a stretch |
| figure | a fixed-price ballpark in the post's currency, only when the post asks for a price or a rate |
| question | the one thing the post leaves open that most changes the estimate, never one it already answers |

The template is the operators' block: a change of wording, of who signs or of
the team's size is a change there, not in the prompt. The only project a draft
may mention is one in `profile/portfolio.md`, the file stage 3 cites cases from,
so a draft never claims work the team has not done; an empty portfolio leaves
the optional line out. The reply is written in the language of the post: an
English one gets the template as it stands, any other gets it translated, with
the company name and the signature left as they are. `REPLY_MAX_CHARS` (1200)
is a hard cap, well above what the template fills.

The figure is the model's estimate from the post alone — `team.md` names no
rate — so it is the first thing to check before sending a draft that has one.

The draft does not go on the card. A bound topic is read by the whole team and
only one of them writes to that client, so the card carries a **✍️ Черновик
ответа** button instead: tapping it sends the draft to that person's DM as a
code block, which Telegram gives a one-tap copy. Someone who has never run
`/start` is told so rather than silently getting nothing.

Drafting costs one more request on the expensive model, so it runs only for
orders that are new (a repost is folded in long before), only for the tiers
in `REPLY_TIERS` — tier A alone by default — and only for a card that goes
out: while the score can keep the card from everyone (`SCORE_MIN` over 1), the
draft waits for it. Set it to `a b` to draft for
doubtful cards too, or leave it empty to turn the feature off; anything else
(`true`, `yes`) stops the start rather than reading as off. The call is
capped by `REPLY_TIMEOUT`: delivery waits on the draft, so a provider that hangs
loses the draft, never the order.

## «Отписал»: written to the client

`orders` and `maybe` say where orders were found; they do not say which of them
were worth writing to. Every card carries a **📨 Отписал** button on a row of
its own, under the post, the text and the draft: whoever wrote to the client
presses it.

* Every copy of the card — the bound topic and every DM it reached, plus the
  one tapped if `/last` drew it — is redrawn with `📨 Отписано: <name> · <time>`
  under the footer, and the button turns into **✅ Отписано**, so the rest of
  the team leaves that client be.
* `/stats` counts it as `pitched` («отписали») under the feed the order came
  from, on the day the order arrived — the same row as its `orders` or
  `maybe`. So for any range, per feed, it reads as "of this range's orders, this
  many were written to", and a feed full of orders nobody takes stands out from
  one that brings work.
* **✅ Отписано** takes the mark back, and the count with it — a thumb slips.
  Only from the one who marked it: anyone else is told who already wrote, and
  an admin may take back anybody's mark and is told whose it was.
* The button carries what it offers (`pitch:<id>:1` to mark, `:0` to take
  back), not a toggle: a tap on a copy drawn before the last change — one
  `/last` drew, say — changes nothing and brings that copy up to date.

The mark lives in `orders.pitched`, apart from the payload the pipeline
rewrites when a score or a draft lands, and the mark and its count are written
in one transaction. The mark keeps the feed and the day it was counted under,
so taking it back takes the count off that same row. The cards of one order
are redrawn one pass at a time, each from what the store holds when its turn
comes, so a tap, the tap that takes it back and a repost cannot leave copies
showing a mark that is no longer there; a copy that went out while the order
was being marked is redrawn once the rest are sent. A card older than the order retention window can no longer
be marked; the counts it already added stay, like every other counter.

## «Блок»: authors whose posts are not read

Some of what reaches the feed is bots: the same fake order, posted into every
chat they are in, reworded just enough to get past dedup. Every card whose
order knows its author carries a **🚫 Блок** button next to «Отписал».

* Admins only. A block quietly costs the whole team whatever that author posts
  next, and anybody can `/start` the bot; anyone else is told so.
* From then on the author's posts stop at the sink: claimed, so they are not
  offered again, counted as `blocked` under their feed, journalled as
  `blocked`, and never queued — no model is billed for a bot. A post already
  on its way is dropped the same way at each step that costs something: before
  stage 2, once a stage-2 slot is free, and after stage 2 answers — a bot's
  burst of copies, all past stage 1 together, is exactly when a block lands.
* A blocked author's order is nobody's to fold into: a bot that copied a real
  order got the card first, and the client posting it after gets a card of
  their own rather than a link on the bot's.
* One block covers every feed of the platform: the key is
  `<platform>:<id>` — `telegram:<sender id>`, `reddit:<name>`, `hn:<handle>`,
  `mail:<forum>/<handle>` — so a bot spamming twenty chats is one tap. In
  Telegram it is the sender's numeric id, not the name on the card: two people
  can share a display name, and a bot changes its own. A channel's own posts
  and an anonymous admin's have the chat itself as the sender and get no
  button — blocking that is `/remove`. Reddit's `[deleted]` gets none either.
* Every card of that author's still in the database is redrawn with
  `🚫 Автор в блоке: заблокировал(а) <name> · <time>`, and the button turns
  into **🔓 Разблокировать**, which lifts the block — a thumb slips. Like
  «Отписал», it carries what it offers (`ban:<id>:1` / `:0`), so a tap on a
  copy drawn before the last change only brings that copy up to date.
* Blocks live in the `blocked` table and are never pruned. `/blocked` lists
  them, `/unblock <key|name>` lifts one once its cards are gone.
* `/block` is the same block for an author with no card to press it on —
  and those cost the most: a chat-activity bot posts thousands of messages a
  week, stage 1 throws every one out, and not one becomes a card. It finds
  the author in the journal, so it blocks only someone who posted in the
  last `JOURNAL_DAYS` — a typo blocks nobody rather than a stranger — and
  says how many posts each one left there, which tells a spam bot from a
  person at a glance. It takes the key, a Telegram id, or a handle, case
  aside: `@name` is a Telegram username and nothing else, `u/name` a Reddit
  account, a bare number a Telegram id, a bare word any of these or an id or
  forum handle elsewhere. Never a display name: those are not unique, and
  plain «Анна» is not the «Анна Смирнова» somebody meant. Entries are parted
  by commas and newlines, and by spaces only between words that each say
  what they are — `@a @b telegram:123` — so bare words side by side stay one
  name: «John Smith» matches nobody, rather than `john` on Hacker News and
  `smith` on Reddit, and `mail:li/acme corp` is the LinkedIn company it
  names. A list is blocked whole or not at all: one entry that names nobody,
  or several authors, is answered with what each entry would block, and
  nobody is. A key typed whole wins over a namesake — Hacker News handles
  keep their case. Any card of theirs still on disk is redrawn as the button
  would, and `/unblock` takes the same id or handle back.
* `/block` looks names up in the journal: with `JOURNAL_DAYS=0` it has
  nothing to look in and says so; the button still works.

The author is whoever wrote the post the order was read from — the pipeline
writes it into the payload as `author: {key, name}`, over anything stage 2's
answer brought under that name — not the `client` stage 2 may have read out of
the text: a bot advertises somebody else's handle as often as its own, and a
post must not get to choose whom an admin's tap blocks. Orders from before this
have no author, and no button.

## Order scoring

Stages 1 and 2 decide whether a post is an IT order at all. Neither knows who
we are, so a real order for 1C, for Unity, for a landing at a tenth of our
rate, or one posted three days ago whose client has already found someone,
reaches the feed exactly like one we would take — and the only filter left was
reading every card to the end. Stage 3 is that reading, done once per order:
how well does it fit this team, and is it still worth answering.

The answer is the first line of the card:

```
🟢 5/5 · Бот с оплатой на aiogram — наше ядро, близко к кейсу из портфолио
📁 Бот записи с оплатой для сети салонов
```

`🟢` 5 and 4, `🟡` 3, `🟠` 2, `🔴` 1, and `⏳` when the order looks stale. The
second line names the closest portfolio cases, when there are any.

**Only a 4 or a 5 makes a card.** `SCORE_MIN` (4) is the lowest score
delivered. It was 5 for a day, and that kept out every order that names no
budget — most of the ones worth answering — so a 4 goes out too: ours, with
one thing a 5 needs missing (the budget, a clear scope, a post under a day old,
a language we read). An order under it is stored with its score, counted
`hidden` («скрыто фильтром») in `/stats`, journalled as `hidden` with why, and
sent to no chat — neither the topic nor the DMs — and no draft is written for
it. `/last` still draws it, with `🙈 Не доставлено: оценка 3/5, в ленту идут от
4/5` under its first line: the way to see what the minimum keeps out.
`SCORE_MIN=5` lets only a 5 through.

Its reposts fold into it like any other's, so an order hidden for what it is —
WordPress, the model's own 3 — stays one hidden order however often it is
posted. One hidden for what its copy lacked is no fold target (`again` in the
score, `store._foldable`): the client's fresh copy of a post that was read
three days late is read on its own, and with `SCORE_MIN=5` so is the reworded
one that adds the budget or the scope, and either may make a card. A verbatim
copy passes over only an original hidden for its age, since the same words
state the same budget. Only facts that put the order under the minimum count:
one hidden at 3 by the model's own number folds, whatever else it lacked.

A card with no score — a provider that timed out, an answer that did not check
out — reads `⚪ без оценки`, is marked `unjudged` and goes to private chats
only, never to the topic: the feed gets nothing the score did not pass, and
nothing is lost for it. With nobody subscribed in private it reaches nobody,
which it would not have before: it is counted `failed`, and the admins get a
DM about it once a day. `SCORE_MIN=1` delivers every card, the way it was
before there was a minimum.

It runs once per **new** order, after dedup — a repost is folded into its
original and keeps the original's score. While `SCORE_MIN` can keep the card
from everyone, the drafted reply waits for the score and is asked only for a
card that goes out; with `SCORE_MIN=1` the two run side by side and the card
waits for the slower. It costs one more request on `MODEL_SCORE` (the smart
model by default), capped by `SCORE_TIMEOUT` (30 s): a provider that hangs
loses the score, not the card. On a chain the models are raced for it, so a
free one that hangs cannot use it all up (see
[models and providers](#models-and-providers)).

What the model is given:

| Part | Where from |
|---|---|
| the scale and the rules | `llm.SCORE_PROMPT` |
| who we are, what we take and refuse, money and format | `profile/team.md` |
| what we have built, one case per `## ` heading | `profile/portfolio.md` |
| today, when the order was posted, what made stage 2 doubt it | the post, stage 2 |
| the parsed fields and the message itself | stage 2, the post |

The scale is anchored to conditions the model can check, because without
anchors nearly everything comes back a 4. A 5 is all of these at once:

* the direction and the stack are ones `team.md` takes — backend, API and
  integrations, webhooks, databases, bots, n8n and Make, parsing, deploy and
  servers — and nothing in it is on its «Не берём» list;
* the post states the scope of the work or lists its requirements;
* it names a budget or a rate, and the work comes to at least $100 at it;
* it was posted less than a day ago;
* it is in English, Russian, Ukrainian or Czech;
* nothing says it is closed.

A 1 is what the team never answers: anything on «Не берём» — frontend,
landings and design, PHP and WordPress, telephony (VoIP, Asterisk, SIP), pay in
equity, a revenue share or commission alone, «DM me» with no task, a free test
install or beta testers, a client in Russia or pay in rubles, a closed or
FILLED post — and a budget under $20 or a post over three days old. Reposts
and crossposts never reach the score: dedup folds them first, and a
crosspost that arrives as its title alone has no scope, so it is no 5.
The reasons and the facts are asked for before the number, for the same
reason. When `team.md` lists what the team takes in order
of priority, the rank breaks the tie for an order that sits between two levels,
and moves it no further. What the team takes or refuses lives in the
profile and not in the prompt: a change of positioning is a change to
`team.md`, the way the reply's wording lives in `REPLY_TEMPLATE`. The profile goes
first in the request and is the same string every time, so a provider that
caches prompt prefixes bills it once.

What comes back is checked wherever it can be, like stage 2's verbatim quote.
The facts a 5 rests on come back as fields of their own, and the code holds
the number to them (`llm._held`) rather than trust that the model held itself
to every line of the checklist:

| Field | Check |
|---|---|
| `score` | one of 1..5, or there is no score |
| `never` | what the team never takes that the order is: named, the score is 1 |
| `scope` | not `true`: 4 at most («нет объёма работ») |
| `budget_usd` | the job in dollars, a figure written as text read as a person reads it ("$5k", "€1.500"). None, or no budget in stage 2's own `budget` — a figure only stage 3 saw is a guess — 4 at most («бюджет не назван»); under $100, 4 at most; under $20, and stage 2 found one, 1 |
| `language` | an ISO code; not `en`, `ru`, `uk` or `cs`: 4 at most |
| — | rubles in stage 2's `budget`: 1. The post's age, from `Post.created_at`: over a day or unknown, 4 at most; over three days, 1 |
| `stale` | caps the score at 2, whatever number the model gave |
| `cases` | kept only when `portfolio.md` has a `## ` heading by exactly that name |
| `summary` | cut at 300 characters, escaped on the card |

The reasons the facts held it back are kept with the score as `held` — in the
journal, and on the card's ❌ line ahead of the model's own `gaps`. The
thresholds are `llm.BUDGET_MIN_USD`, `llm.BUDGET_FLOOR_USD`, `llm.FRESH_FOR`,
`llm.OLD_AFTER` and `llm.LANGUAGES`; the prompt is written from them, so the
model is told the numbers the code holds it to. A reason written where the
model was asked for null — «ничего», "N/A", «нет ограничений» — is no reason.
Keys stage 2's answer brings under the name of a later call (`score`, `check`,
`reply`, `hidden`, `unjudged`) are dropped there: they would stand for it.
`scripts/replay.py` scores each post as if it were read ten minutes after it
was posted (`llm.READ_AFTER`): its captures are days old by the time they are
replayed, and every order would be held back for its age.

**Vacancies are checked, not scored.** A staff vacancy (tier V) is no order
for the scale above, so `VACANCY_CHECK` (on) sends it to `MODEL_SCORE` with
`llm.VACANCY_PROMPT` and `team.md`, for three facts: `work` — `remote`,
`hybrid`, `office` or `unknown`; `closed` — what keeps a contractor in Ukraine
or Czechia out, a US-only role, W-2 or 1099, a citizenship or a clearance; and
`our_stack`. Its card goes to the vacancies' topic only when the work is
`remote`, nothing closes it and it is our stack; anything else — an office, a
hybrid, a vacancy that does not say it is remote — is `hidden` like an order
under the minimum, with the reasons as its note. A vacancy the check could not
be had for goes to private chats only, headed `💼 Вакансия · без проверки`.
`VACANCY_CHECK=0` sends them unchecked, as before.

The profile is two markdown files under `PROFILE_DIR` (`profile/` by default),
in the repo, so an edit is a reviewed commit that deploys itself. HTML comments
in them are notes for whoever edits them and never reach the model. Keep a case
to one to three lines — what was built, the stack, the domain, the size — and
no client names; past about 12 000 characters the startup log says so, because
every scored order pays for all of it.

Scoring is on out of the box, for both tiers: doubtful cards are the ones read
by hand, so the ones a score saves most time on. There is nothing to switch on;
`SCORE_TIERS` is only there to narrow it — `a` scores clean orders only, an
empty value turns it off, and with it the minimum: an unscored tier is
delivered as it always was — and anything else in it (`true`, `1`) stops the
start rather than quietly reading as "off". So do a `SCORE_MIN` outside 1..5
and a `VACANCY_CHECK` that reads as neither on nor off. A missing, empty or
unreadable `team.md` stops the start too, while either the score or the
vacancy check is on, and since the self-check validates the repo's own
profile, `deploy.sh` refuses such a commit before restarting anything. A
portfolio with no cases yet is only a warning: orders are then scored against
`team.md` alone. `/status` shows what is on, the chain, the minimum, whether
vacancies are checked and how many cases the portfolio has.

If the score itself breaks — the provider hangs, answers a bare number, the
profile cannot be read — the card goes out without it, to private chats only;
the vacancy check the same. The order is already stored by then, so a card
that is not sent is an order lost for good, and the score is never worth that.
A repost folded in while the card was waiting on the score or the draft is on
the card when it goes out.

Every order also keeps the message it was read from, whole, in `orders.text`.
The card links to it next to the client — `👤 @client · 📄 исходный текст` — as
a deep link into the bot, `/start text_<id>_<sig>`: the text arrives in the DM
of whoever tapped it, like the draft does, and that `/start` subscribes nobody.
The source link on the card goes to the chat, which is no help once the client
has deleted the post or to a reader who is not a member there. The text lives
as long as the order does; an order from before this was kept says so.

The link is signed — an HMAC of the order id keyed off `BOT_TOKEN` — because
order ids count up from one, and unsigned, every order still on disk would be
a loop away for anyone who can find the bot. Rotating the token retires the
links on old cards, which only live a week anyway. The bot learns its own
username for the link at startup and keeps retrying until Telegram answers, so
a `getMe` that failed once does not leave every card without it.

## Forum job boards, by mail

The n8n and Make communities both post client work in one section — `Jobs` and
`Hire a Pro/Hire Help` — and both forbid reading the site with a script: their
rules say so and `robots.txt` closes the section feeds and the search. So
nothing here touches either site. Instead the account is subscribed to those
sections, the forum mails it on every new topic, and `sources/mail/` reads that
mailbox. n8n's `Questions` and `Help me Build my Workflow` are read the same
way, but only for a topic that offers to pay: the rest there is free advice.
Their Skool and Discord communities are not read at all: the rules there say no
as well. Subreddits are another matter — see [Reddit](#reddit).

Switch it on by adding `mail` to `SOURCES` and filling the `MAIL_*` block in
`.env.example` (Gmail: IMAP enabled in settings, 2FA on, an **app password** —
the account password will not do). It is a source like the others: not listed in
`SOURCES` it is never loaded, so a host with no mailbox still runs the Telegram
side, and a mailbox that will not open takes down its own adapter and nothing
else.

**Nothing in the inbox is ever modified.** The folder is opened with `EXAMINE`
and every fetch is a `BODY.PEEK`, so the server itself refuses to set `\Seen`,
and neither `STORE`, `DELETE` nor `CLOSE` is ever sent. The mailbox stays
exactly as a human left it.

A letter goes to the models when all of this holds:

| Check | Why |
|---|---|
| `X-Discourse-Post-Id` present, no `In-Reply-To` | the first post of a topic; replies carry the reference, digests carry no post id |
| `List-ID` names a watched section | `jobs.community.n8n.io`, `hire-help.hire-a-pro.community.make.com`, `questions.community.n8n.io` or `help-me-build-my-workflow.community.n8n.io`, with `X-Discourse-Category` as the fallback when the forum's host is in `Message-Id` or `List-Archive` |
| subject is not an advert | `[for hire]`, `[offer]`, `for hire`, `hire me` — contractors selling themselves, not clients buying |
| `X-Discourse-Sender` is not us | `MAIL_SELF`, default `nightloom` |
| a question board's topic talks money | n8n `Questions` and `Help me Build my Workflow` only: an offer to pay, a budget or a sum, a hire, a freelancer (`PAID`). Most topics there are people after free advice; the rest are `unpaid`, counted and journalled |
| `X-Discourse-Topic-Id` is new | claimed in `mail_seen`, which `prune_seen` never touches. The key names the feed too (`mail:n8n:4120`): topic ids are per forum and the boards are in the same range, so a bare id would let one board silence the other |

The subject's shape (`n8n Community: <title>`, `📣 <title> — Make Community`,
or Discourse's bracketed `[n8n Community] [Jobs] <title>`) is used to lift the
title out, not to reject anything: the headers have already said what the letter is,
and a forum changing its subject format must not quietly cost us orders. A
subject that does not match is logged and read anyway.

What passes is a `Post` like any other: the title, a blank line, the whole post
with the forum's signature block cut off; the topic link from `List-Archive`;
the forum handle as the author; the letter's `Date` as when it was posted; and
an `about` line naming the board, the way an HN comment carries its thread's
title. It is shown to stage 2 as where the post was made and kept out of the
`dev_evidence` check: every post from the board carries the same words
("n8n work"), and a quote of them would pass anything as tier A. From there it is the pipeline's: stage 1, the strict stage-2
gate, dedup against every other feed, the score, the draft and the ordinary
order card — tier B, one with no quote say, to private chats only. Both prompts name
workflow automation and integrations (n8n, Make, Zapier) as development
outright, or the whole board would read as `not_dev` and be dropped without a
card. Nothing outside a watched section ever reaches a model: the rest of the
inbox stops at the headers.

This used to be the other way round — a word list labelled every first post
**наш** or **общий** and sent it straight to the chat, which filled up with
every topic the boards had. `mail_seen` is the ledger that path kept, so the
topics it already sent are not sent again. Beside it the sink keeps its own
claim, as for every feed, and forgets it after a week; the ledger is what stops
a letter redelivered months later from becoming an order again.

Every section is a feed like any other (`📬` in `/list`, ids `mail:n8n`,
`mail:make`, `mail:n8n-questions` and `mail:n8n-build`), and `/stats mail` has the pipeline's columns with one in front:
`letters`, every letter from that section, then `seen`, the new topics that
reached the models, and on from there. The gap between the first two is what the
headers stopped, and each of those letters lands in a `rej:<verdict>` bucket —
`reply`, `not_a_post`, `self_promo`, `ours`, `unpaid`, `no_topic` — next to stage 2's own
reasons, so "forty letters, two orders" is a question `/stats` answers rather
than one that needs the log. `dupes` also counts a second letter about a topic
already queued.

The forum holds a new topic for about ten minutes before mailing it, which is
its own setting and not worth working around — so the loop polls once a minute
(`MAIL_POLL`) and IDLE would buy nothing that matters. Position is kept as
`UIDVALIDITY` plus the highest uid handled; a first run starts at the newest
letter rather than replaying the inbox as alerts, and a mailbox rebuilt under a
new `UIDVALIDITY` re-baselines the same way. A mailbox with nothing in it yet
still writes that baseline down, so the first letter to ever arrive is an alert
and not a starting point.

The cursor moves one letter at a time and only once that letter is queued, so
nothing is ever walked past: a `FETCH` the server refuses, or a queue write that
fails, ends the cycle with the cursor still behind the letter and the whole
batch is read again a minute later. A topic is written to `mail_seen` only once
the queue has taken it, for the same reason: a queue write that fails, or a
crash between the two, leaves it unclaimed for the next read, which then finds
it in the sink's own claim if it got that far. Once queued, a topic is the pipeline's: a
provider that is down, or a card Telegram will not take, holds it in `pending`
and retries it there, like any other post — the mailbox has already moved on.

Retrying a `FETCH` is bounded, because one letter must not be able to stop the
feed for good: one that keeps failing is given up on after `MAIL_RETRIES` (5)
cycles with an `ERROR` naming the uid. A mailbox that stops answering reaches
the admins exactly like a dead LLM provider does: after `MAIL_ALERT_AFTER`
failed cycles, repeated every `MAIL_ALERT_EVERY` seconds — and the alert says
whether it was the mailbox or something after it, so a full disk does not send
anyone looking at their app password.

Before trusting the filter against a real inbox, dump one:

```bash
set -a && . ./.env && set +a && uv run python scripts/mailprobe.py 5
```

It prints the headers of the last few letters, the verdict each one gets and the
post the models would get — read-only, like everything else here. `--all` prints
every header, which is how to spot one the filter does not know about yet.

To see what the models make of real topics before a prompt change is deployed,
write them out and replay them — nothing is claimed and nothing is sent, and
the last lines of the replay are one per topic: the order it became, or the
stage that stopped it and why (`stage1`, `rejected:self_promo`, …):

```bash
uv run python scripts/mailprobe.py 300 --brief -o mail.jsonl
uv run python scripts/replay.py run mail.jsonl
```

Later, and deliberately not in this version: a weekly Jobicy pull as a list of
companies to write to.

## LinkedIn job alerts, by mail

Job alerts set up on a personal LinkedIn account arrive in the same mailbox:
that account's Gmail forwards everything from `jobalerts-noreply@linkedin.com`
to `MAIL_USER`. So it is not a source of its own but a second kind of letter in
`sources/mail/` — one connection, one cursor, the same read-only guarantees,
`/mail` and the same alerts. It is on whenever `mail` is in `SOURCES`;
`MAIL_LINKEDIN=0` switches it off, and those letters are then counted as
`li_off` — not `foreign`, which is for mail from nowhere we watch. Nothing here opens `linkedin.com`:
not for a job's description, not for the jobs past the six a letter shows. The
site's rules forbid it, the same as the forums'.

A letter is a digest (`email_job_alert_digest_01`) or the confirmation a new
alert sends (`email_job_alert_confirmation_01`); both carry real jobs and both
are read the same way, by the line, out of the `text/plain` part. Two lines of
head (`Your job alert for <query> in <place>` and the count, or `…has been
created:`), then a block per job — title, company, location, up to two flag
lines (`This company is actively hiring`, `Apply with resume & profile`, which
are dropped) and `View job: <url>` — separated by rules of dashes. Everything
from `See all jobs` on is the footer, with the account owner's name in it, and
is cut before anything is read. There is no description, rate, format or date
per job: remote and freelance are visible only where someone wrote them into
the title.

So both gates judge such a post by its title. Stage 1 does not see the `about`
line, and its prompt says it outright: a listing of only a title, a company and
a place is judged by the title alone. Stage 2 reads a contract, freelance,
day-rate or fixed-term title as an order and any other IT title as a vacancy,
never takes the missing description for `no_task` or for a reason to set
`is_order` false, and writes the card's title and description from the title,
the company and the place.

Every such post is `title_only`, and what that means is the pipeline's to
decide. A staff vacancy from it is not sent (see [The strict
gate](#the-strict-gate)): it made six cards a letter, each naming a role and no
task. A contract, freelance or fixed-term title still makes a card, since the
title alone says there is paid work, and there are few of them. What stage 2
wrote as its description from three lines is the title again or a guess, so
the listing's own lines replace it: the score and the draft read them, and the
card quotes them with this line under them:

> 📭 _В письме больше ничего нет: описание задачи — по кнопке «Пост»_

Such a card is folded only by the hash of its text, as a card made of the text
is: the role is folded across letters by `mail_seen` already.

| Check | Verdict when it fails |
|---|---|
| top `Authentication-Results` is Gmail's (`mx.google.com`) and has `dkim=pass` for `linkedin.com` or a subdomain — without it a forged `From` would become an order | `li_unsigned`: nothing queued, its alert id not believed |
| at least one job block in the letter | `li_empty` for a known template (the format changed — a `WARNING`), `li_template` for an unknown one |

A block of anything but the three lines — a banner above the title, a new flag,
a head that was not recognised and ran into the first job — is read as it
stands and on its own: its lines are the text, it is keyed by its job id, and it
has no company to merge it by or block it under. A guess would merge two
companies' jobs into a role neither of them is, and key the next one under it.
A block whose link has no job id is counted in `rej:li_block` and its letter
journalled.

The template is a hint, not a gate: a letter in a template this code does not
know, whose body still reads as jobs, is delivered and the template is logged.
A letter whose alert id cannot be found (`List-Unsubscribe`, `savedSearchId=`
in a link, `ssid_` in the tracking) is delivered too, under `mail:li`. Both are
bookkeeping, and bookkeeping is not worth an order. The three verdicts above go
to the [journal](#the-journal) with the subject and the jobs made out, a line
each — never the body, whose links carry tokens.

Each alert is a feed, `mail:li:<savedSearchId>`, named `LinkedIn · <query> ·
<place>` from the letter's head. Alerts are made on the site and not known in
advance, so their names are kept in `mail_feeds` as the letters come, and `/list`
and `/stats mail` know them after a restart. `/stats` counts `letters` per alert,
`jobs` (the job blocks in them) and then `seen`, the posts that reached the
models.

A post is a **role**, not a job id: one company posts one role city by city
under different ids (six for one ElevenLabs role in the sample), and alerts
overlap. So inside a letter the same company and title — case and spacing
aside — are one post with every location on it, and across letters the role is
claimed in `mail_seen` as `mail:linkedin:<company>|<title>` for
`MAIL_LI_ROLE_TTL` (30 days, counted from the claim). A role from a second
alert in that time is a `dupe`, and journalled as `li_repeat` with the key it
matched, since a role is a guess about two jobs being one; after it, it is a new order — a company that
opens the role again in half a year is not a repeat. The cost of that key is
one company posting the same title for different clients within the TTL,
which reads as a repeat: an agency's `Freelance DevOps Engineer` twice in a
month is one post.

| `Post` field | From |
|---|---|
| `text` | title, company, then each location, a line each |
| `url` | `https://www.linkedin.com/jobs/view/<id>/`, rebuilt from the id: the letter's own link carries tokens and is stored nowhere |
| `author` / `author_id` | the company / `li/<company>`, so «Блок» silences an agency on every alert at once |
| `created_at` | the letter's `Date`: the job's own is not in it |
| `about` | which alert it came from, and that only the title, company and location are known |
| `title_only` | always: a staff vacancy from it is not sent, and a contract's card says the task is behind the link |

A letter is up to six posts, each handed over in turn and claimed once the
queue has it, as forum topics are. A queue write that fails stops the cycle with
the cursor still behind the letter; the next read finds the roles before it
claimed (`dupes`) and goes on from the one that failed.

The alerts come every day, so a day and a half without a letter that was read
is the forwarding broken, or every letter refused — which from here would look
like quiet. It is counted from the last letter read, or from when
LinkedIn reading was switched on (the first start with it, or `MAIL_LINKEDIN`
back from 0) if none has been since, so a forward broken
from day one counts and weeks of it being off do not. `/status` says how long
ago the last one came, with a ⚠️ past 36 hours, and the admins get one message
per silence.

To see what the gates make of real letters without sending anything — the
number of roles that get past each stage, say after a prompt change:

```bash
set -a && . ./.env && set +a
uv run python scripts/mailprobe.py 300 --brief -o li.jsonl
uv run python scripts/replay.py run li.jsonl
```

`--save DIR` writes the letters themselves as `.eml`, for writing a test from a
new kind of letter. They hold live tokens and the owner's name: `*.eml` is in
`.gitignore`, and they stay on the machine. The plan, the numbers from the
sample and the open question of what LinkedIn should feed are in
[docs/linkedin-alerts-plan.md](docs/linkedin-alerts-plan.md).

## Reading modes (Telegram)

| Variable | Default | Meaning |
|---|---|---|
| `TG_API_ID`, `TG_API_HASH` | — | the reader account's app credentials, from my.telegram.org |
| `TG_SESSION` | — | the reader's session string, minted by `scripts/login.py` |
| `POLL_INTERVAL` | `75` | seconds between polls of the `🕓` chats |
| `SWEEP_INTERVAL` | `180` | seconds between sweeps of the `⚡` chats, for what the live stream missed |
| `MAX_JOINS_PER_DAY` | `3` | joins a day, so the account does not look like a spammer |

A chat is probed when added. Publicly readable chats are polled on a timer
and the account never joins them (`🕓`). Chats that require membership are
joined and consumed from the live update stream (`⚡`), with a periodic sweep
covering disconnects. Private invite links are always `⚡` and count against
`MAX_JOINS_PER_DAY`; if the account is already a member, no join happens and
the quota is untouched.

The cursor of a chat moves past every message read, text or not. It used to
move only on a new message with text, so a hundred pictures or join notices in
a row — one poll's worth — held it in place for good: every poll read the same
hundred, and nothing after them was ever read.

`/remove` matches the stored list first — by id, `@username`, or title — so a
chat that was deleted or that kicked the account can still be removed. Only if
nothing matches does it resolve the reference over the network. `/list` prints
each source's id for exactly that reason.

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

### Continuous deployment

Every push to `main` deploys itself: `.github/workflows/deploy.yml` sshes into
the VPS and runs `./scripts/deploy.sh` there. The script's output is the run's
log and its exit code the run's colour, so a failed self-check or a bot that did
not stay up is a red run and an email, not something found a day later. The
Actions tab can start a run by hand (`workflow_dispatch`) to redeploy without a
new commit. Runs never overlap: a push that lands mid-deploy waits for it.

Nobody is at a terminal during those runs, so the token prompt above is off and
the pull has to authenticate by itself. A read-only deploy key does that, and is
the safer credential to leave on the box:

```bash
ssh-keygen -t ed25519 -N '' -f ~/.ssh/tgparser_deploy -C tgparser-vps
git remote set-url origin git@github.com:nightloom-dev/tg-parser.git
git config core.sshCommand "ssh -i ~/.ssh/tgparser_deploy -o IdentitiesOnly=yes"
```

Add the public key under the repo's Settings → Deploy keys **without** write
access, then run `./scripts/deploy.sh` once by hand: the first pull is where ssh
asks to trust github.com's host key, and with nobody at the terminal later it
would refuse instead. Never put a token in `.env`: that file is loaded into the
bot process wholesale via `EnvironmentFile`, and a classic PAT grants write
access to every repository you own.

The runner gets in with a second key, generated anywhere and good for nothing
but a deploy:

```bash
ssh-keygen -t ed25519 -N '' -f gha_deploy -C github-actions
```

Its public half goes into the deploying user's `~/.ssh/authorized_keys` on the
VPS, pinned to the script:

```
command="/path/to/tg-parser/scripts/deploy.sh",restrict ssh-ed25519 AAAA... github-actions
```

`command=` runs the deploy whatever the client asks for, and `restrict` turns off
the shell, forwarding and the pty, so a key leaked out of GitHub can redeploy
`main` and do nothing else. The private half and the rest go into the repo's
Settings → Secrets and variables → Actions:

```bash
gh secret set VPS_SSH_KEY < gha_deploy
gh secret set VPS_HOST --body <host>
gh secret set VPS_USER --body <user>
gh secret set VPS_KNOWN_HOSTS --body "$(ssh-keyscan -p <port> <host>)"
gh secret set VPS_PORT --body <port>   # only when sshd is not on 22
```

`VPS_KNOWN_HOSTS` pins the VPS's host key, so the runner refuses anything else
that answers on that address — scan it from a machine that already trusts the
VPS. Delete `gha_deploy` once it is stored. sshd has to accept the runner from
anywhere, since GitHub's runners do not have fixed addresses.

The script `sudo`s to install the unit and restart the service, and over ssh
there is nothing to type a password into: deploy as root, or give the deploying
user `NOPASSWD` for `systemctl`, `install` and `journalctl`. `install` as root
writes any file, so the second is root-equivalent too — it only saves the key
from being root's.

## The journal

The queue forgets a post the moment it has a verdict, and `stats` keeps only
numbers. So until the journal, a post stage 1 threw away left nothing behind —
not its text, not which model said no, not under which prompt — and an order
lost to a gate could only be found by going back to the chat by hand.

The `journal` table keeps one row per post, whatever became of it:

| Column | What it holds |
|---|---|
| `outcome` | where it ended: see below |
| `reason` | stage 2's reject, or why a source skipped it |
| `post` | the post: text, link, author, time, `about` — without the platform's raw payload, and without its context, which is other posts' rows |
| `stage1` | the model that answered, the prompt's version, which batch, its size and the post's place in it; `fallback` when stage 1 could not answer and passed the batch through, `struck_out` when it kept failing on this post alone |
| `stage2` | the model, the prompt's version, the preceding messages it was shown, and the answer as parsed: `is_order`, `reject`, the verbatim `dev_evidence`, the tier and the fields |
| `dup` | the order it was folded into, `hash` or `fuzzy`, and the ratio it cleared |
| `score`, `reply` | a new order's score and draft as asked: the model, the prompt's version, the answer (the score's as the model gave it and as the card shows it, `held` included; the draft's text) — all null when the call got no answer, and no key at all when the tier is not scored or drafted. A vacancy's check goes under `score` |
| `card` | where the card went: how many group topics and DMs have it, and `dry_run`. `order` says the order was stored; none of either is a card nobody saw |
| `tries`, `note` | attempts without a verdict, and the last error |

| Outcome | Meaning |
|---|---|
| `skipped` | a source turned it away before the queue: a Telegram message with no text (`no_text`; the media type in `note`, and `album:<id>` for a picture whose caption may sit on another message of its album), a forum letter whose subject reads as a contractor's (`self_promo`) or that names no topic, a subreddit post too old to be new (`too_old`, `before_added`). Once per post, and never for one the claim ledger shows was read |
| `queued`, `passed` | waiting for stage 1, or through it and waiting for stage 2 |
| `stage1` | stage 1 said no |
| `not_order` | stage 2: nobody offering work at all |
| `rejected` | stage 2: a reason in `DROP_REASONS` |
| `empty` | older rows only: stage 2 called it an order and filled in nothing to identify it by, and the post was dropped. Such a post is an `order` (or a `dup`) now, its card made of its own text, and `note` says so |
| `unparsed` | stage 2 struck out on it; still tried every 6 hours |
| `dup` | folded into an order already sent |
| `order` | a new order; `order_id`, and the tier in `stage2` |
| `hidden` | a new order stored with no card: its score under `SCORE_MIN`, or a vacancy that failed its check; why in `note` |
| `blocked` | its author was blocked with «Блок» or `/block`: stopped at the sink, or dropped on its way through the pipeline; the key in `note` |
| `gave_up`, `unreadable` | a week in the queue without a verdict, or a queued row that could not be read back |

A post handed to the pipeline ends in one of `stage1` … `unreadable` (`blocked` among them), or is
still in `pending`; the self-check holds the pipeline to that through a
provider that fails at random and three restarts. The prompt's version is a
hash of its text, so the same post read before and after an edit says what
the edit did; the `prompts` table keeps the text behind every version a model
has answered under — stage 1's depends on `DROP_REASONS`, the score's, the
vacancy check's and the draft's on `profile/`, so the repo alone cannot say. Rows are kept `JOURNAL_DAYS` (14) after their last write — a
claim is kept 7 — and `0` keeps none; a row is never swept while its post is
still queued. A write the database will not take is logged and costs the post
nothing.

`scripts/dump_all.py` writes the whole of it to `journal.jsonl`, the prompts
to `prompts.json`, and with `--hn`, `--mail` and `--reddit` checks those
feeds the way it checks every chat: each post the platform shows now, with
what production did with it — `missed` is one nobody read (the script's
docstring has the rest). On the box,
`sqlite3 tgparser.db "SELECT outcome, reason, COUNT(*) FROM journal GROUP BY 1, 2"`
is the funnel with names on it.

## Testing the gates

`scripts/eval.py` measures what the journal can only show after the fact: how
many real orders the gates let through. It reads a labelled set — capture rows,
or rows of `journal.jsonl`, with a `label`: `order`, `not_order`, or the
stage-2 reason a post should be turned away with — and asks each stage about
every labelled row, so a stage-1 miss does not hide what stage 2 would have
said. A row without a label is context: a chat capture can be labelled here
and there and keep its conversation.

```bash
uv run python scripts/eval.py evals/hard_cases.jsonl
uv run python scripts/eval.py evals/*.jsonl --each-model --runs 3 -o report.json
```

It prints, per configuration, the orders through stage 1, through stage 2 and
end to end, the non-orders let through, the reject reasons that matched, and
every lost order with the stage and model that lost it. A call that errs or
times out (`--deadline`), and a stage-1 batch the model never answered, are no
verdict and counted apart — they say nothing about the prompt. `--each-model`
asks each link of the chains on its own, since in production whichever is up
answers; `--runs` repeats it and flags the posts whose verdict moves;
`--shuffle SEED` reorders the stage-1 batches, each post keeping its context;
`--min-recall 0.95` exits 1 below that, or when nothing could be measured, for
holding a prompt edit to a number. A reason label the configuration does not
drop is expected as a card: tier B, or tier V for `vacancy` — except, when
stage 2 is run, a `vacancy` whose post is `title_only`, which the pipeline
never sends. A LinkedIn row written before posts carried that key is read as
`title_only` all the same (`capture.posts`), so a week's journal replays the
way the bot reads it now.
What an answer means for delivery is read through `pipeline.stage_2_outcome`,
the same function the pipeline uses.

`evals/hard_cases.jsonl` is a seed: the edge cases the gates are most likely
to get wrong — an order at the end of a long post, past stage 1's 1500
characters; one split across two messages; automation for a non-IT team;
project work paid monthly; a digest with one real order in it — each with a
`note` on why it is labelled so. Real ones belong next to it: the orders the
journal shows as rejected, once somebody has read them.

## Tests

```bash
uv run python test_pipeline.py
```

GitHub Actions runs it on every push and pull request (`.github/workflows/test.yml`);
the deploy runs it again on the VPS before it restarts anything.
