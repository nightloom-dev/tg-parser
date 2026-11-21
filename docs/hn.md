# Hacker News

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
month as orders. A reader stopped longer than that — `/off`, or down — reads
back to `HN_MAX_AGE` too, and the stretch before it is counted (`gap`, shown
in `/status`), logged and alerted, once: nobody is to take it for a quiet
week. This alert and the missing thread's are each counted once, when they
happen; one that reaches no admin — Telegram down — is kept and sent with a
later poll, before anything newer, less often the longer no admin can be
reached ([bot.md](bot.md)). It is kept in memory: a restart forgets it,
and the log has it whole. Only top-level comments become posts; replies and anything HN
took down (`[flagged]`, `[dead]`, `[deleted]`) are skipped. A search answers
with 1000 hits at most and will not page past them, so a bigger answer is read
by moving the upper bound of `created_at_i` down to the oldest hit and asking
again.

Each post is the comment as text — paragraphs kept, every link replaced by its
full `href` (HN cuts the visible text of a long URL short, and that is where the
application form is) — with the thread's title as its `about`, so stage 2
knows it is reading a hiring thread. The link on the card is the
comment itself. HN has no private messages: the author on the card is a handle,
and the post says how to reach them. Cards come out in English, like any order
written in English.

408, 429, 5xx, timeouts, dropped connections and a 200 that is not a search
response (`notjson`, rather than an empty month) are retried twice, honouring
`Retry-After`; if they still fail, the poll waits for the next interval. Any
other 4xx goes to the supervisor. Every failed attempt is counted in
`/stats hn`.

To see what the source would read before switching it on — or after, to check
the title patterns against a new month — dump the real threads, read-only, and
replay them through the pipeline. The replay needs the provider key from
`.env`, and is safe with it sourced: `replay.py` always writes into `replay-scratch.db`
(or `REPLAY_DB`) with `DRY_RUN` on, whatever `.env` says.

```bash
uv run python scripts/hnprobe.py -m 3 --show -o hn.jsonl
set -a && . ./.env && set +a && uv run python scripts/replay.py run hn.jsonl
```
