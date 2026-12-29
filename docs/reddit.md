# Reddit

Read through [Monid](https://monid.ai), by the call: AnyAPI's
`/reddit.subreddit_posts`, which gives the same newest page Reddit's own
`/r/<sub>/new` shows. Reddit's anonymous ways in have been gone since November
2026 — its Atom feeds answer 404, its `.json` listings 403 — and its API wants
a registered app. Arctic Shift, the free archive this source read after that,
has had no new posts since 2026-12-17: every request answered, nothing newer in
any of them. Its reader is still here, switched off
([below](#the-archive-reader)).

| File | What it is |
|---|---|
| `provider.py` | what the poller asks of whoever sells the listing: `fetch_new(subs, cursor)`, and what may go wrong. Another provider is another module like `monid.py` |
| `monid.py` | Monid's client: routes, retries, what a call cost |
| `poller.py` | what is new, how often each subreddit is read, the day's budget, the alerts |
| `store.py` | the list, each subreddit's last read, the ids seen, losses not told yet |
| `adapter.py`, `arctic.py` | the archive reader, and what the two share: the list and a post's text |

| Variable | Default | Meaning |
|---|---|---|
| `REDDIT_PROVIDER` | `monid` | `monid`, or `arctic` for the archive reader |
| `MONID_API_KEY` | — | required with `monid`: the bot does not start without it. Made at [app.monid.ai](https://app.monid.ai/access/api-keys) and shown there once; scopes `runs:create` and `runs:get`, and `wallet:read` for the balance. Never logged: errors are quoted with it cut out, and redirects are not followed |
| `REDDIT_PRIORITY` | — | subreddits always read at the fastest pace, and the only ones read past the day's budget; they have to be on the list as well |
| `DAILY_BUDGET_USD` | `2` | dollars a day the calls may cost ([the budget](#what-it-costs)) |
| `REDDIT_MAX_AGE` | `259200` | oldest post, in seconds, still read as new; shorter than the 7-day claim retention and at least 24h, four intervals of the slowest tier |

**The key goes into the production `.env` before the deploy.** The self-check
does not need one and passes without it; the bot then refuses to start,
`deploy.sh` rolls back to the version before, and everything the bot does
stands still for the half minute in between. `/off reddit` is no way round it.

The list of subreddits is not a setting: it is kept in the database and changed
from the bot ([below](#the-subreddit-list)).

## What was measured first

On 2026-12-22, eleven calls for $0.0021 before the code was written:

| Asked | Found |
|---|---|
| how fresh | r/AskReddit's newest post was 21 seconds old |
| how many posts a page | 24-25 on `albatross` and `backchannel`, whatever `limit` says; 100 on `crawl4ai` |
| `forhire+AskReddit+webdev` | "not found" on two routes, a 502 on the third: **one subreddit a call** |
| a subreddit that does not exist | not a 404: a 200, `COMPLETED`, free, with `found: false`. The end of a paged list is the same answer |
| `backchannel` against `albatross` | the same posts and text, 2-3s either |
| `crawl4ai` | $0.00032, 15-24s, every line break, list and link address gone from the text |

So a cycle over all the subreddits is a call for each, and how often each is
read is the whole price. `crawl4ai`'s hundred posts a call would have made it
four times cheaper to page, but an order without its links is worth less than
that, so it is only the last way round a failure.

## The subreddit list

Added and removed from the bot, exactly like Telegram chats — `/add r/forhire`,
`/remove r/forhire` (or its `reddit:forhire` key) — and kept in `reddit_subs`,
so a change takes effect at once and survives a restart. It stops at 300. A
fresh deployment reads nothing until the first `/add`, and says so at startup.

`/add` reads the subreddit's page before it writes anything down, and that is
its first read: what is on it is written down as seen and not delivered. A name
no route finds is refused. When Monid does not answer, the answer is "not now"
(`registry.Later`) and `/add` asks again by itself, up to three tries; when it
refuses for good — no money, no key — the answer says why. The newest post is
named with its age, and one older than a month comes with a warning.

## A read

`PARALLEL` (5) workers, each taking the subreddit that is due the most, the
fastest tier first. A read of one subreddit:

1. **Its newest page.** A post is new when no page showed it before: told by its
   id and nothing else. A date would lose the post a moderator let through
   after it was written, which takes its place below posts read long ago.
2. **The page after it**, while nothing on the page was known, up to `PAGES`
   (3). Pages overlap and a post is offered once. A pinned post stands on top
   of every page, so knowing it does not stop the read. A page that is not
   there or is empty may be the end of the list or one the source missed this
   once: the read is made again, and after three times what lies below is told
   as lost.
3. **Written down only when the read is whole**: ids to `reddit_seen`, the time
   and the newest post to `reddit_polls`. A page that fails after the first
   leaves nothing marked, so the next read goes down again to where the last
   one ended, and the claim ledger drops what was already handed over.

Ids are kept 7 days after a page last showed them (`SEEN_FOR`), as long as the
core's own claims. A post new by its id may still be no news, and goes to the
journal instead of the models:

| Reason | What it was |
|---|---|
| `before_added` | on the page at the subreddit's first read, or older than all of it: it was there all along and slid up when others were deleted |
| `listed_late` | not there when the subreddit was last read, and older than `REDDIT_MAX_AGE` by now: let through after days |
| `too_old` | written since the last read and older than `REDDIT_MAX_AGE` before anybody read it: a loss, alerted |
| `removed` | shown as `[removed]` or `[deleted]`: nobody can answer it. Its id is not kept, so if it is shown again within `REDDIT_MAX_AGE` it is new |

**The first read of a subreddit delivers nothing.** One that the archive reader
left behind has lost what was written since its cursor; the posts of it still
on the page are journalled as `before_added`, and the hours are told once, in
one message for the whole list.

**A post approved late is found only while it is on the first page.** With
known posts on that page nobody asks for the next one, and a post let through
when 25 newer ones were already there stands below it: never read, and nothing
can tell that it was missed. A page of r/forhire covers 14 hours, so there a
moderator has that long; at 150 posts a day it is 4 hours, at 300 two. Reading
deeper is a call more for every read.

**A loss** is what was written between the newest post the last read saw — not
the time of that read, since a listing may lag — and the oldest post three
pages reach, or the age limit. It is counted (`gap`), written to `reddit_lost`
in the transaction that moves the subreddit past it, and told with the times;
the row leaves only once an admin got the message.

### How often

| Tier | Subreddits | Read every |
|---|---|---|
| 1 | `REDDIT_PRIORITY`, and the best of the rest up to 20 | 20 min |
| 2 | the next 80 | 2h |
| 3 | all the others | 6h |

The best are the ones that brought the most orders and vacancies in 30 days,
then the most doubtful posts, then the most posts of any kind; ranked again
once a day and whenever the list changes. A subreddit so busy that a page and a
half of new posts would pile up in its interval is read sooner, never faster
than every 20 minutes: by its busiest hour of about the last day, not by the
last read, or a quiet night would put the next one off until half the morning
is below the third page. Over about 2500 posts a day even 20 minutes are too
long at the peak; what is lost then is told. One moved to a faster tier is read
at once, and one switched off leaves its place to the next. Each interval is up
to a tenth longer or shorter by chance (`JITTER`), and a first or late read is
due again anywhere in its interval, so that the calls spread out rather than
come in a burst.

### What it costs

A call is $0.0003. Two hundred and fifty subreddits in these tiers come to
1440 + 960 + 600 = 3000 calls, $0.90 a day, about $27 a month: what reading
all of them every two hours costs. Half these intervals (`poller.TIERS`) are
twice the price. A page after the first is a call of its own. What is
planned and what was spent are both in `/status`, and
`test_a_day_of_polling_costs_what_was_planned` runs a day of it by a false
clock.

- **`maxCost` $0.0004 goes with every call.** Monid refuses a dearer one before
  it runs. The limit is never raised by the code: a route that got dearer is
  left alone for an hour and the admins are told; when all of them did, reading
  stops.
- **`DAILY_BUDGET_USD`** is counted from what the calls say they cost, by the
  day of the counters. A call whose end nobody saw — a timeout, a 5xx of
  Monid's own, `/off` in the middle — is booked at the most it may cost: what
  is spent may be a little less than `/status` says, never more. At the whole
  budget only `REDDIT_PRIORITY` is read (with none on the list, the first
  tier); at 120% nothing is until the next day, and `/add`, whose check is
  paid, says so. What was not read then is read next, as far as
  three pages reach.
- **Set a budget control in Monid's workspace too.** This one counts what this
  bot spends and nothing else the key is used for.

### When a call fails

The routes in order: `backchannel` twice, `crawl4ai`. `albatross` was the first
until Monid dropped it on 2026-12-28. `badger` and
`scrapecreators` are not used: dearer, and they fail more. A cursor is good on
the route that gave it, so a second page is asked of that one only.

| Answer | What is done |
|---|---|
| 202, or a run still `RUNNING` | `GET /v1/runs/{id}`, less and less often, up to a minute; then the next route |
| `COMPLETED` | not a success yet: `providerResponse.httpStatus` is read |
| the provider's 5xx or 408, a `FAILED` run | once more, with a new key, then the next route |
| `found: false`, or the provider's 404 | the next route is asked; when it agrees, a miss. Three misses in a row and the subreddit is not read any more, the admins are told, and `/add` brings it back. Counted only while at least as many subreddits are found as are missing; else it is a failure of the provider, `err:missing` |
| 400, `Unknown route` | Monid dropped the route: the admins are told once, it is not asked for an hour, the next route is |
| 429 | everybody waits for `Retry-After`, an hour at most; up to a minute the same request is repeated after it |
| a timeout, a dropped connection, Monid's own 5xx | the same request once more under the same `Idempotency-Key`, so it is not paid for twice; then the next route |
| `BLOCKED`, 401, 403, 402 | **reading stops** and the admins are told why, again every day. Mend it, then `/off reddit` and `/on reddit`, or a restart |
| a 404 or 410 with Monid's own error code, every route gone or over `maxCost` | **reading stops**, the admins are told, and one read every 15 minutes asks again: refused, it is free. When it goes through everybody reads on and the admins hear of it. Monid lost the endpoint for some hours on 2026-12-29 |

Every try is a run of its own and has a key of its own; only a repeat of a
request nobody saw the end of goes under the same one.

A read that failed is made again after two minutes, twice as long each time,
never later than its interval. After ten failures in a row over all the
subreddits nothing is asked for a minute; when the first read after it fails
too, for two, and so on up to a quarter of an hour.

## What the admins hear

Besides the losses, the stop and a subreddit switched off:

| Alert | When |
|---|---|
| the balance is low | under $3, looked at every half hour; with how many days it lasts. A key without `wallet:read` is told of once, and a balance nobody could read for a day |
| many errors | over 10% of the requests of 15 minutes, from 10 requests on; over again under 5%, and told as begun four times a day at most |
| no new posts | nothing new in any subreddit for 30 minutes, while the reads made since should have found 20 by how often each subreddit is written in: what Arctic Shift did, and no error says it. A couple of hundred subreddits come to 20 within the half hour, five quiet ones in several hours; three days of nothing are told whatever was expected |
| the budget | at 100% and at 120%, once a day each; and when the plan itself is dearer than the budget |
| subreddits are not read | for an hour or three of their intervals, whichever is longer, and a quarter of an hour more: one message, one more for those that joined them after three hours, and one when all are read again |

Each is told when it begins, once more every day it lasts, and at most once an
hour when it comes and goes; one that reached no admin is kept and sent later
(`notify.Owed`).

## In the bot

`/list reddit` shows each subreddit, how long ago its newest post was written,
how often it is read, and the ones switched off. `/status` shows what is wrong
first; then how many subreddits are read at which pace, how late posts came over
the last day (p50 and p95 of the time from a post to the bot), today's reads,
calls and new posts, what they cost of the budget, and the balance. New posts by
subreddit are in `/stats reddit`, as for every feed.

## Trying a key

`scripts/redditprobe.py` reads a subreddit through the same client, with no
database and nothing sent: whether Monid takes the key, how fresh the page is,
what it cost, and the balance.

```bash
MONID_API_KEY=… uv run python scripts/redditprobe.py forhire --pages 2 --show
```

## The text

On `r/forhire` the title carries the tag and the headline — `[Hiring] Django
dev for a 3-week build` — and plenty of posts say everything there, so it is
part of the text the models read, above the selftext. The selftext is Reddit's
own Markdown, less the zero-width space its editor writes where someone wanted
a blank line. The archive writes `&`, `<` and `>` as entities, and they are
taken back; Monid gives them as they are. It gives no flair on the main route,
so whether a post is `[Hiring]` or `[For Hire]` is read off its title. A link post's text is its title. Beyond that the selection is the same
as Telegram's — the same stage-1 classifier, the same strict gate, the same
dedup — so a `[For Hire]` post is rejected by the model as `self_promo`, not by
a filter here.

## The archive reader

`REDDIT_PROVIDER=arctic` reads [Arctic Shift](https://arctic-shift.photon-reddit.com)
instead, a public archive of Reddit behind a plain JSON API: no key, no bill. It
is off because the archive has had no new posts since 2026-12-17; nothing was
taken out of it, and everything below is about it alone. The list, `/add`,
`/remove` and the claim ledger are the same, and while Monid is read the
archive's cursors are moved along with it, so switched back it goes on from
there: it finds new what Monid read in the last minutes, and the ledger drops
it. Switched back to Monid, each subreddit goes on from its own last read.

It depends on one person's archive, which promises nothing, and Reddit's terms
do not bless third-party archives. So nothing here assumes it is up: a round
that cannot read it keeps every cursor.

| Variable | Default | Meaning |
|---|---|---|
| `REDDIT_INTERVAL` | `300` | seconds between the starts of two rounds — how late an order may arrive, on top of the ~15s the archive takes to read it; under 60 it reads as 60, with a warning, since a round is a request per subreddit |
| `REDDIT_MAX_AGE` | `259200` | as above, and here also the longest outage nothing is lost in; at least the hour before the stale alert plus an interval and the ten-minute look back, and over 49h for the second look at hidden posts |
| `REDDIT_USER_AGENT` | `tg-parser/0.1 (+…)` | the archive asks callers to say who they are; put your contact in it |

`REDDIT_LIMIT` and `REDDIT_JOBS_DEPTH` belonged to the Atom reader before it and
are read by nothing now; the log names either one at startup when it is set.

`/add` asks for the subreddit's newest post in the archive, with no retries; a
name the archive has no post of is refused. It cannot tell a quiet subreddit
from a private or banned one. Every subreddit is a request of its own: the
archive answers `a,b` and `a+b` with an empty list rather than an error. At two
requests in flight, half a second apart, three hundred take about four minutes.

### A round

Every `REDDIT_INTERVAL` seconds, counted from the start of the last round, so a
restart does not make the interval shorter:

1. **How far the archive has read Reddit.** One request for the newest post in
   the whole archive. No subreddit is read past it, so a post the archive has
   not read yet is still ahead of every cursor. When this request fails, the
   round reads no subreddit — without it no cursor can be moved safely — and
   only looks hidden posts up again.
2. **Every subreddit from its cursor.** A cursor per subreddit in
   `reddit_cursor`: the moment up to which it is read. A read starts
   `LOOKBACK` (10 min) before it, oldest first, a hundred posts a page.
3. **The hidden posts due a second look** (below).

The archive reads a post ~14s after it is written — measured 2026-11-18 over a
few hundred, 151s the worst — and not strictly in the order they were written,
so a post can turn up in the archive after its subreddit was read past it. The
ten-minute look back finds it; the claim ledger drops what is read twice, and
`late` in `/stats reddit` counts what it finds.

Once an hour, and at the first round after a start, every subreddit is read
six hours back instead (`SWEEP_DEPTH`): a post the archive adds hours after it
was written — filling in an outage of its own once it reads Reddit live again —
is behind every cursor by then, and would be found no other way. It costs about
one request a subreddit an hour; what it finds is counted as `late` too.

The six-hour read is the heavy question, and the one a loaded archive answers
422. A subreddit turned away for it is read the usual ten minutes back in the
same round, so it is not left unread, and its long read is asked for again at
every round until it is answered; the round's log line says how many are still
owed one. The hour's sweep is done whoever failed. Until 2026-12-14 one failed
subreddit made the next round a sweep of them all: once the archive turned
away most six-hour reads, every round was a sweep, took half an hour, and the
stale alert came at nearly every one.

A page holds a hundred posts, and `after` is exclusive in the archive: the next
page is asked for from the second of the last post again, so several posts
written in one second are all read across a page break. A subreddit's cursor,
once it is read to the end, goes to the round's start or the archive's newest
post, whichever is older. One that is days behind — after an outage — reads ten
pages a round (`PAGES`), a thousand posts, and goes on from where they ended
next round rather than holding the others up.

A post is read as new only if it was written after its subreddit was added and
within `REDDIT_MAX_AGE`: `/add` does not replay a backlog of stale orders, every
one of them billed, and a post that old never outlives its own claim, kept a
week — without the age limit it would come back as a new order once its claim
was swept. The read is asked from there, so older posts are not even fetched.

A post the archive files under another subreddit than the one asked for is not
read, and `foreign` counts it; `Post.source` is the subreddit the post itself
names, so the per-feed statistics in `/stats` stay honest.

#### Requests and errors

`PARALLEL` (2) requests at a time, `REQUEST_GAP` (0.5s) between two starting:
under the "couple of requests per second" the archive says a normal user never
has to think about. Every answer carries `X-RateLimit-Reset`; a 429 is waited
out for that long by every request after it, not just the one that got it, and
so is the two-second pause after a 422 "slow down a bit" (`BUSY_PAUSE`): a 422
is the archive's own query timing out under load, the header says nothing on
it, and a request two seconds later is often answered. A 408, 429 or 5xx, a
timeout or a dropped connection is tried twice more, 5s and 15s later (or after
the wait the 429 named, when that is under a minute); a 422 twice more, two
seconds apart. A wait longer than a
minute is not sat out: every request inside it fails at once without being
made, so the round ends and the next one asks again, and the stale alert comes
if it lasts. A wait the archive names is believed up to an hour — its window is
a minute, and a reset in milliseconds must not stop the reader for good — and
`/add` keeps to the one the rounds were given, answering "not now" without a
request. Any other 4xx is the archive refusing the question as asked — a
parameter it no longer takes — and is not retried: for a subreddit it is that
subreddit's failure, for the round's first request it goes to the supervisor,
which logs it and backs off. A 200 whose body is not `{"data": [...]}` is an
error too, never an empty subreddit. Every failed attempt is counted in
`/stats reddit` as `err:<kind>`.

A subreddit whose read fails keeps its cursor, and the next round reads that
stretch again; the others move on. Only a round that read every subreddit is a
heartbeat for `/status`; any other is a `poll_fail`.

### What Reddit hides

The archive reads a post when it is written, and a post Reddit hides at that
moment — held by the spam filter or AutoModerator for a moderator, removed,
deleted — is archived as its title alone, with `[removed]` or `[deleted]` for a
body and `removed_by_category` saying why (`reddit`, `moderator`,
`automod_filtered`, `deleted`, …). Nobody can answer such a post, so it is not
an order; it goes to the journal as `skipped`, reason `removed`, with why in
`note`, and is counted once as `removed`, however many rounds read it again.

The archive reads a post once more 48 hours after it was written — 48.0–48.1h
for 86 of 100 r/forhire posts measured on 2026-11-18, and the other 14 were
never read again — and marks it with `_meta.retrieved_2nd_on`; that is when a
post a moderator approved in between shows its body. So a hidden post is kept
in `reddit_held` and looked up again by id 49h after it was written. One that
shows now is delivered then — late, but not lost — and counted as `approved`;
its journal row goes from `skipped` to `queued`. One the archive has read again
and still hides is done with: nothing later would show an approval. One it has
not read again yet is looked up every 4h while the next look would still find
it young enough to read as new. A post its author deleted, or that Reddit's own
staff took down, is not looked up at all: waiting changes nothing. A lookup the
archive refuses as asked (a 400) is not made again for those posts, and the
log says so. With `REDDIT_MAX_AGE` under 49h there is no second look, and the
startup log says so.

The share is large: of those 100 r/forhire posts, 81 were still hidden two
days on — 49 by the subreddit's moderators (AutoModerator among them), 32 by
Reddit's spam filter. Whatever a moderator approves later reaches the feed two
days late, and one approved after the archive's second read never does.

A post approved in the minutes after it was written, before the archive got to
it, needs none of this: the archive reads it shown, and it arrives like any
other.

### When reading stops

A subreddit unread for an hour (or three intervals, if that is longer) — every
round since failed, or none ran — is an alert, once per subreddit: which ones,
since when, and by when reading has to be back for nothing to be lost, which is
the oldest cursor among them plus `REDDIT_MAX_AGE`. One that falls behind while
others still are is named in an alert of its own. It says so too when the
archive itself is behind Reddit by more than a quarter of an hour. A subreddit
still unread once its cursor is older than `REDDIT_MAX_AGE` is alerted once
more: what it missed is being lost by the minute. When every subreddit is read
again, a message says that, and one that falls behind after is named afresh.

A subreddit whose cursor is older than `REDDIT_MAX_AGE` by the time it is read
lost what was written in between: the round reads it from the age limit, the
admins get an alert with the times for every such subreddit, so the posts can
be read by hand, and `gap` goes up in `/stats reddit`. Every time — a loss is
never one alert too many. The stretch is written to `reddit_lost` in the same
transaction that moves the cursor past it, and counted and logged right then;
the alert goes out at the end of the round, or before the error goes up when
the round fails, and a round that is stopped half-way leaves it to the next
one. The stretch leaves `reddit_lost` only once an admin got the alert: one
that reached nobody — Telegram down — is kept (`notify.Owed`, the keeper
every source's alerts share) and tried again with the rounds, at its pace,
and a restart, which forgets the keeper, builds it again out of
`reddit_lost`. The alerts of subreddits unread and read again are kept the
same way, in the order they were made. Alerts that reach nobody go to the
log whole, once.

A cursor ahead of the clock by more than five minutes — written by a clock that
was wrong — would make every post up to it look read; the subreddit is read
again from its floor and the cursor put back on the clock.

A subreddit that has been on the list a day since the start with nothing read
from it is named in the log once: the archive answers a private or banned
subreddit exactly like a quiet one.

### From the Atom reader

The Atom reader kept one mark for every subreddit in `reddit_read`: when its
last complete poll began. A subreddit with no cursor yet starts its first read
there (less the look back, or the six hours of a sweep), or where it was added
if that is later, so the days
between the feeds going away and this version are read — as far as
`REDDIT_MAX_AGE` reaches; what is older is alerted as lost like any other gap.
`/status` counts from the mark too until the first round has run. The mark is
read and never written; a fresh database has none and starts every subreddit
where it was added. The Atom reader's counters (`pages`, `jobs_*`, `stale`,
`short`) keep their labels in `/stats` for the days they were counted.

### Its numbers in the bot

`/list reddit` shows each subreddit, how long ago its newest post was written,
and when it was added. `/status` shows how far every subreddit is read (⚠️ past
the hour that is alerted), how far behind Reddit the archive is when that is
more than a quarter of an hour, how many hidden posts wait for a second look
and how many were approved today, any loss or failed round, and today's rounds,
requests, new posts and hidden ones.

`scripts/dump_all.py --reddit` still reads the archive, back a week for every
subreddit, and says what production did with each post (`hidden` is why Reddit
hid one; [the journal](operations.md#the-journal)): of a week after 2026-12-17
it finds nothing.

Checked and rejected: Arctic Shift's `fields` cannot select
`removed_by_category` or `permalink` (a 400), so posts are fetched whole, ~3 KB
each; reading the whole archive's newest posts in one stream instead of a
request per subreddit would fetch every post on Reddit to keep a few hundred
subreddits' worth.
