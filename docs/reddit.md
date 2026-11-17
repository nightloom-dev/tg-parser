# Reddit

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
