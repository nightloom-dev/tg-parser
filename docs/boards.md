# Job boards

Five job boards, read off what each one publishes for anyone to take — an RSS
feed, a public JSON API, an API behind a free key — and nothing else of the
site. Every listing goes into the same queue as a Telegram message or a
subreddit post and meets the same two gates: most are staff vacancies, some
are contracts. The marketing, sales and community roles among them pass as
Web3, a niche of its own whose sub-niches are roles ([pipeline.md](pipeline.md)),
and reach only the users who chose it.

| Key | Board | Read from | Its terms, as kept here | Read every |
|---|---|---|---|---|
| `remoteok` | Remote OK | `remoteok.com/api` (JSON) | a link to the listing on remoteok.com, Remote OK named as the source, no logo | 30 min |
| `hashtagweb3` | Hashtag Web3 | `hashtagweb3.com/jobs/feed.xml` | the board credited with a deep link, ≤120 requests a minute, backoff with jitter, an honest User-Agent, pay and requirements not altered | `BOARDS_INTERVAL` |
| `web3career` | web3.career | `web3.career/api/v1` (JSON, a key) | the link is the listing's `apply_url` as it comes — never its `url`, so a listing without one is not read — the key kept private | `BOARDS_INTERVAL` |
| `cryptojobslist` | CryptoJobsList (and crypto.jobs, the same board) | `api.cryptojobslist.com/jobs.rss` | a link to the listing's canonical URL | `BOARDS_INTERVAL` |
| `remotive` | Remotive | `remotive.com/remote-jobs/feed` | a link back, Remotive named as the source, at most four reads a day — and see below | 6 h |

The feed is `boards:<key>`, and the card names the board — «📋 Доски вакансий ·
Remote OK» — which is the credit the boards ask for; its link is the one they
name. Measured on 2026-11-18: Hashtag Web3 ~80 listings a day, gathered from
crypto and fintech companies' hiring pages (a fifth of them Stripe's);
CryptoJobsList 100 in its feed, undated; Remote OK one to six a day, of every
field; Remotive a handful a week, held back 24 hours by the board itself;
web3.career up to 100 a read.

| Variable | Default | Meaning |
|---|---|---|
| `BOARDS` | every board | which boards, by their key in `sources/boards/boards.py`; one that takes a key is read once it is set, and until then is skipped — the others are read, and `/list`, `/status` and the log say which key is missing |
| `BOARDS_INTERVAL` | `900` | seconds between reads of a board — how late a listing may arrive; a board that asks for fewer reads (`Board.every`) is read less often |
| `BOARDS_MAX_AGE` | `259200` | oldest listing, in seconds, still read as new, and how far back a board is read the first time; longer than every board's interval and lag together (Remotive's 6 h and a day), or the bot will not start |
| `WEB3CAREER_TOKEN` | — | web3.career's API key, free from web3.career/web3-jobs-api; it goes in the query of every read and never into a log |

**The list of boards is code, the choice is configuration.** Each entry in
`BOARDS` is a key, the board's own name, what to read, the form it is in — a
reader in `feeds.py`: `rss`, `remoteok`, `web3career` — how often it may be
read, how long it may go quiet, and the setting its key is in when it takes
one. A new board is one more entry there, a reader if none fits, and its key in
`BOARDS`; the adapter names none of them, and the self-check holds it to that.
Boards are not managed with `/add`: each one takes a reader of its own.

**Which boards, and which not.** Only a board whose own terms allow reading it
with a script is on the list, under the conditions in the table. Looked at on
2026-11-18 and turned down: cryptocurrencyjobs.co, remote3.co, cryptojobs.com,
laborx.com and builtin.com — their terms forbid scripts, crawlers or automated
requests; cbrecruitment.com and web-3.pallet.com — gone; beincrypto.com/jobs —
the site's own vacancies behind a Cloudflare wall, not a board. Their content
can only arrive by mail or through a Telegram channel they run, like the n8n
and Make forums'. Remotive is the one in two minds: its feed's and API's
terms say "share our jobs further" with a link back and the board named, while
its general terms forbid reposting listings to "messaging groups", reading the
site by "automated means" without written permission, and commercial use, and
its API's terms call "displaying our jobs in order to collect signups" a
breach — and the bot asks for `/start`. It is read through the feed on the
feed's conditions, taking the published feed as that permission; dropping
`remotive` from `BOARDS` is the switch if that reading is wrong, and it has to
be weighed again before the bot charges anyone. Hashtag Web3's terms also ask
that a listing's pay and requirements are not altered: the card's pay is stage
2's reading of the listing's own figure, and the link carries the original.

**Reading a board.** Every board answers with its latest listings and no way to
ask for those after a given one, so each read takes the whole answer and the
board's own ledger, `board_seen`, says which listings are new to it. A row is
renewed at every read the listing is in and goes a month after the board
stopped showing it: a listing stays up for a month or more, while the claim
ledger forgets a post after a week, and without its own ledger every listing
still up a week later would come back as new. The listings new to the board go
to the sink oldest first. The first read of a board meets everything it
already lists: a dated listing is read if it is new enough, like any other, and
an older one, or an undated one — CryptoJobsList dates nothing, and its
hundred may go a month back — is journalled as skipped, `before_added`. Expect
the first read to hand over the last three days of every board at once. On a
later read a listing new to the board and dated more than `BOARDS_MAX_AGE` ago
is `before_added` too when it went up before the board was first read — a
newer one came down and it moved up into the answer — and `listed_late` when
it is dated before a clean read that did not show it: the board listed it late
under the date it went up elsewhere. Otherwise it is `too_old`: it went up
while the board could not be read and was too old once it could, a loss,
counted (`lost`) and alerted with its link. An alert that reaches no admin —
Telegram down — is kept and sent with a later read of any board, less often
the longer no admin can be reached ([bot.md](bot.md)), in memory:
a restart forgets it, and the log has it whole. Remotive shows a listing a day
after it went up, dated then (`Board.lag`), so `BOARDS_MAX_AGE` has to cover a
day and six hours, which the bot checks at start.

A board shows only its latest listings — Hashtag Web3's hundred are a day and
a bit — so an outage longer than that loses what scrolled past, and nobody can
ask the board for it. A read that finds not one listing of the board's last
answer in this one says so: counted as a `gap` and alerted. A board that
changed its ids looks the same, and is as worth telling.

The ledger is written only once the whole answer has been handed over: a sink
that raises halfway leaves the answer unread, and the next read hands it over
again, the claim ledger dropping whatever did get through. A board that keeps
validators — CryptoJobsList an ETag, Remotive a Last-Modified — is asked with
them whether anything changed, and a 304 is a clean read with nothing in it
(`unchanged`); the validators too are kept only once their answer is handed
over, so a read that died is never answered "not modified".

**A listing as a post.** The board's own fields go first, one a line —
the role, `Company`, `Location`, `Salary`, `Employment`, `Tags` — then the
description as text: stage 1 reads a post's first 1500 characters and stage 2
its first 4000, and a description runs to 40 000. The author is the employer,
so «Блок» on a card blocks a company across every board (`boards:<company>`).
`about` tells stage 2 it is reading one opening on a job board. A listing with
no description — five of a hundred on Hashtag Web3, whose description is
then only the fields it repeats — is `title_only`, and becomes a short vacancy
card with the link. Fields a board writes at the top of the description
(«Company:», «Position:», «Location:») are lifted out only when they repeat
the listing's own or fill one it lacks; one that says more — «Location: Ohio
residents only» under «Remote» — stays in the text. What a board writes round
the employer's text is cut: CryptoJobsList's category links and its closing
«Apply here 👉», glued to the employer's last sentence as often as not (an
employer's own «Apply here: …» stays), Hashtag Web3's «View full job
details», and Remote OK's closing paragraph, whose tag is the reader's own IP
address in base64 — read by the server, the server's address, which the card
would hand to every user; should the paragraph be reworded, any «R» and base64
that decodes to an IP address goes all the same. Remote OK writes four
listings in five double-encoded («â€”» for «-»), which is read back as the
UTF-8 it was.

**When a board fails.** One board's trouble is its own: each board is read
by a task of its own, on its own clock, and the others are read on time. When
a board was last asked is written down, so a deploy — every push to `main` —
waits out the interval rather than reading Remotive a fifth time in a day.
408, 429, 5xx, timeouts, dropped connections, a Cloudflare browser check
(`antibot`) and a 200 that is not the feed (`notfeed` — an HTML error page)
are retried twice, with jitter, honouring `Retry-After`, and then wait for the
next interval — or for the `Retry-After`, up to a day, when that is longer.
A board failing every read for six hours is alerted once. Any other 4xx — the
feed gone, the key refused — is not retried at once and is alerted at once,
with what to check; a board read with a key is not followed through a
redirect, since web3.career answers a key it refuses with one to the page that
sells keys, and that redirect is a refusal too. Either alert is written down
and repeated only after the board has read cleanly in between; one that
reached no admin is taken back and said again with the next failed read. A bug in
reading a board — a shape the reader never met — is that board's failed read,
and an answer not one entry of which reads as a listing is one too (`parse`):
the board changed its format. Entries that read as no listing among others
are counted (`unreadable`). A board that shows nothing new for longer than
its `quiet` — two days for Hashtag Web3 and web3.career, three for
CryptoJobsList, a week for Remote OK, two weeks for Remotive — is alerted once
per quiet spell, written down so a deploy does not repeat it — taken back
when it reached no admin, and said with the next read: a feed nobody
updates answers 200 with the same listings, which is how remote3.co's had
stood since August when it was looked at. Every failed attempt is counted in
`/stats boards`.

To see what the boards would hand over before switching them on — or after,
to check a board still reads — read them, read-only, and replay the posts
through the pipeline. Neither needs the database; the replay needs the provider
key from `.env`, and is safe with it sourced: `replay.py` always writes into
`replay-scratch.db` (or `REPLAY_DB`) with `DRY_RUN` on. A probe is a read like any
other, and Remotive's four a day include it: `-b` reads one board.

```bash
uv run python scripts/boardprobe.py --show -o boards.jsonl
set -a && . ./.env && set +a && uv run python scripts/replay.py run boards.jsonl
```
