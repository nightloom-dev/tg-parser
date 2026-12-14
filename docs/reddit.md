# Reddit

Read out of [Arctic Shift](https://arctic-shift.photon-reddit.com), a public
archive of Reddit that reads every new post seconds after it is written and
serves it over a plain JSON API: no key, no Reddit app, no OAuth, no bill.
Reddit's own anonymous ways in are gone — since November 2026 its Atom feeds
(`/r/<sub>/new.rss`, what this reader used before) answer 404 and its `.json`
listings 403 — and its API wants a registered app and OAuth this project does
not depend on.

The price is a dependency on one person's archive. It promises nothing: it
says it may answer slowly or not at all, and Reddit's terms do not bless
third-party archives. So nothing here assumes it is up — a round that cannot
read it keeps every cursor, the admins hear of a subreddit unread for an hour,
and of any post too old to read by the time it came back. The client is
`sources/reddit/arctic.py`; the reading and the alerts are `adapter.py`.

| Variable | Default | Meaning |
|---|---|---|
| `REDDIT_INTERVAL` | `300` | seconds between the starts of two rounds — how late an order may arrive, on top of the ~15s the archive takes to read it; under 60 it reads as 60, with a warning, since a round is a request per subreddit |
| `REDDIT_MAX_AGE` | `259200` | oldest post, in seconds, still read as new, and so the longest outage nothing is lost in; has to be shorter than the 7-day claim retention and at least the hour before the stale alert plus an interval and the ten-minute look back, and over 49h for the second look at hidden posts (below) |
| `REDDIT_USER_AGENT` | `tg-parser/0.1 (+…)` | the archive asks callers to say who they are; put your contact in it |

`REDDIT_LIMIT` and `REDDIT_JOBS_DEPTH` belonged to the Atom reader and are read
by nothing now; the log names either one at startup when it is still set.

## The subreddit list

Which subreddits are read is not configuration. They are added and removed from
the bot, exactly like Telegram chats — `/add r/forhire`, `/remove r/forhire` (or
its `reddit:forhire` key) — and kept in the `reddit_subs` table, so a change
takes effect at the next round without a restart and survives one. A fresh
deployment reads nothing until the first `/add`, and says so at startup.

`/add` checks before it writes anything down: one request for the subreddit's
newest post in the archive, with no retries. A name the archive has no post of
is refused — no such subreddit, or one nobody outside it has ever read. One the
archive could not answer about right then (its 422 "Timeout. Maybe slow down a
bit", a 429, a timeout) is not added either, but that answer is "not now"
(`registry.Later`), and `/add` asks again by itself: up to three tries, 30s and
then 60s apart. The answer names the newest post and how old it is; one older
than a month comes with a warning, since the archive cannot tell a quiet
subreddit from a private or banned one. The name has to be Reddit-shaped
(letters, digits and `_`, 2–21 characters).

The list stops at 300, because every subreddit is a request of its own every
round: the archive answers `a,b` and `a+b` with an empty list rather than an
error (checked 2026-11-18), so there is no merged listing to read. At two
requests in flight, half a second apart, three hundred take about four minutes
a round.

## A round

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

### Requests and errors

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

## What Reddit hides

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

## When reading stops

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

## From the Atom reader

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

## In the bot

`/list reddit` shows each subreddit, how long ago its newest post was written,
and when it was added. `/status` shows how far every subreddit is read (⚠️ past
the hour that is alerted), how far behind Reddit the archive is when that is
more than a quarter of an hour, how many hidden posts wait for a second look
and how many were approved today, any loss or failed round, and today's rounds,
requests, new posts and hidden ones.

## The text

On `r/forhire` the title carries the tag and the headline — `[Hiring] Django
dev for a 3-week build` — and plenty of posts say everything there, so it is
part of the text the models read, above the selftext. The selftext is Reddit's
own Markdown with `&`, `<` and `>` written as entities: they are taken back, and
the zero-width space Reddit's editor writes where someone wanted a blank line is
dropped. A link post's text is its title. Beyond that the selection is the same
as Telegram's — the same stage-1 classifier, the same strict gate, the same
dedup — so a `[For Hire]` post is rejected by the model as `self_promo`, not by
a filter here.

`scripts/dump_all.py --reddit` reads the same archive back a week for every
subreddit and says what production did with each post (`hidden` is why Reddit
hid one); see [the journal](operations.md#the-journal).

Checked and rejected: Arctic Shift's `fields` cannot select
`removed_by_category` or `permalink` (a 400), so posts are fetched whole, ~3 KB
each; reading the whole archive's newest posts in one stream instead of a
request per subreddit would fetch every post on Reddit to keep a few hundred
subreddits' worth.
