# Job boards

Five job boards, read off what each one publishes for anyone to take — an RSS
feed, a public JSON API, an API behind a free key — and nothing else of the
site. Every listing goes into the same queue as a Telegram message or a
subreddit post and meets the same two gates: most are staff vacancies, some
are contracts, and the marketing, sales and community roles among them are no
niche and stop at the gates like anywhere else.

| Key | Board | Read from | Its terms, as kept here | Read every |
|---|---|---|---|---|
| `remoteok` | Remote OK | `remoteok.com/api` (JSON) | a link to the listing on remoteok.com, Remote OK named as the source, no logo | 30 min |
| `hashtagweb3` | Hashtag Web3 | `hashtagweb3.com/jobs/feed.xml` | the board credited with a deep link, ≤120 requests a minute, an honest User-Agent | `BOARDS_INTERVAL` |
| `web3career` | web3.career | `web3.career/api/v1` (JSON, a key) | the link is the listing's `apply_url` as it comes, the key kept private | `BOARDS_INTERVAL` |
| `cryptojobslist` | CryptoJobsList (and crypto.jobs, the same board) | `api.cryptojobslist.com/jobs.rss` | a link to the listing's canonical URL | `BOARDS_INTERVAL` |
| `remotive` | Remotive | `remotive.com/remote-jobs/feed` | a link back, Remotive named as the source, at most four reads a day | 6 h |

The feed is `boards:<key>`, and the card names the board — «📋 Доски вакансий ·
Remote OK» — which is the credit the boards ask for; its link is the one they
name. Measured on 2026-11-18: Hashtag Web3 ~80 listings a day, gathered from
crypto and fintech companies' hiring pages (a fifth of them Stripe's);
CryptoJobsList 100 in its feed, undated; Remote OK one to six a day, of every
field; Remotive a handful a week, held back 24 hours by the board itself;
web3.career up to 100 a read.

| Variable | Default | Meaning |
|---|---|---|
| `BOARDS` | every board that can be read as configured | which boards, by their key in `sources/boards/boards.py`; unset, the ones that take a key are read only once it is set |
| `BOARDS_INTERVAL` | `900` | seconds between reads of a board — how late a listing may arrive; a board that asks for fewer reads (`Board.every`) is read less often |
| `BOARDS_MAX_AGE` | `259200` | oldest listing, in seconds, still read as new: also how far back a board is read the first time, and the longest outage nothing is lost in |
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
and Make forums'. Remotive's general terms forbid reposting its listings to
"messaging groups" while its feed's say "share our jobs further"; it is read
through the feed on the feed's conditions, and dropping `remotive` from
`BOARDS` is the switch if that reading is wrong.

**Reading a board.** Every board answers with its latest listings and no way to
ask for those after a given one, so each read takes the whole answer and the
board's own ledger, `board_seen`, says which listings are new to it. A row is
renewed at every read the listing is in and goes a month after the board
stopped showing it: a listing stays up for a month or more, while the claim
ledger forgets a post after a week, and without its own ledger every listing
still up a week later would come back as new. The listings new to the board go
to the sink oldest first; one dated more than `BOARDS_MAX_AGE` ago is
journalled as skipped, `too_old`. The first read of a board meets everything it
already lists: a dated listing is read if it is new enough, like any other, and
an undated one — CryptoJobsList dates nothing — is journalled as
`before_added`, since it may be a month old. Expect the first read to hand over
the last three days of every board at once.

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
card with the link. What a board writes round the employer's text is cut:
CryptoJobsList's category links and «Apply here», Hashtag Web3's «View full job
details», and Remote OK's closing paragraph, whose tag is the reader's own IP
address in base64 — read by the server, the server's address, which the card
would hand to every user.

**When a board fails.** One board's trouble is its own: the others are read on
time. 408, 429, 5xx, timeouts, dropped connections and a 200 that is not the
feed (`notfeed` — a Cloudflare page, an HTML error) are retried twice,
honouring `Retry-After`, and then wait for the next interval. Any other 4xx —
the feed gone, the key refused — is not retried at once; the admins are told
once, with what to check, and again only after the board has read cleanly in
between. A board that shows nothing new for longer than its `quiet` — two days
for Hashtag Web3 and web3.career, three for CryptoJobsList, a week for Remote
OK, two weeks for Remotive — is alerted once per quiet spell, written down so a deploy does not repeat it: a feed nobody updates
answers 200 with the same listings, which is how remote3.co's had stood since
August when it was looked at. Every failed attempt is counted in `/stats
boards`.

To see what the boards would hand over before switching them on — or after,
to check a board still reads — read them, read-only, and replay the posts
through the pipeline. Neither needs the database; the replay needs the provider
key from `.env`, and is safe with it sourced: `replay.py` always writes into
`replay.db` (or `REPLAY_DB`) with `DRY_RUN` on.

```bash
uv run python scripts/boardprobe.py --show -o boards.jsonl
set -a && . ./.env && set +a && uv run python scripts/replay.py run boards.jsonl
```
