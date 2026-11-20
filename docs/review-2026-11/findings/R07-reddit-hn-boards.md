# R07 — Sources: Reddit (Arctic Shift), Hacker News, job boards

Scope covered: `src/tgparser/sources/reddit/` (`adapter.py`, `arctic.py`,
`store.py`), `sources/hn/` (`adapter.py`, `api.py`, `threads.py`, `store.py`),
`sources/boards/` (`adapter.py`, `boards.py`, `feeds.py`, `store.py`), read in
full; `scripts/hnprobe.py`, `scripts/boardprobe.py`; `docs/reddit.md`,
`docs/hn.md`, `docs/boards.md`, the relevant parts of `docs/sources.md`, the
boards section of `docs/product/decisions.md`; the card code the sources'
attribution depends on (`delivery/telegram.py`: `render`, `_where`,
`_open_link`, `_keyboard`, `_pay`, `alert`, `_send`); `core/pipeline.sink`,
`core/registry.supervise`; the test lists of `tests/test_reddit*.py`,
`test_hn.py`, `test_boards.py` (the filtered self-check runs `reddit`, `hn`,
`boards` green at the start: 30, 16 and 30 checks). Terms of use read on the web on 2026-11-20: Remotive (API page, GitHub
README, Terms of Use of March 2026), Remote OK (the API's own `legal` field),
Hashtag Web3 (`terms-of-use.md`, `agents.txt`), web3.career (API docs' terms),
CryptoJobsList (`/api-access`, `/terms`), Arctic Shift (API README), Reddit
(User Agreement, Public Content Policy, Developer Platform help), YC/HN (Terms
of Use as quoted on HN, Algolia HN API page). Scratch repros:
`/tmp/claude-0/-home-user-tg-parser/07046903-e027-55b9-ab42-9bbcb2d5205c/scratchpad/r07/`.

Not covered: the live parse of today's feeds — this session's network proxy
refuses every one of the hosts (remoteok.com, hashtagweb3.com,
api.cryptojobslist.com, remotive.com, hn.algolia.com,
arctic-shift.photon-reddit.com: `403 agent proxy: no rule allows this host`);
web3.career needs a key that is not here. The feeds' text was seen through a
web reader (Remote OK's API, Remotive's and Hashtag Web3's RSS, CryptoJobsList's
RSS all answer and look like what the readers expect), but not run through
`feeds.py`. `scripts/dump_all.py --reddit` (outside my list). CryptoJobsList's
full Terms text (the web reader returned only its privacy half).

## Findings

### R07-001 [P1] Remotive's terms forbid exactly this use: a paid bot, signups, Team groups
- **Where:** `src/tgparser/sources/boards/boards.py:99-112` (the `remotive` entry), `.env.example:92` (`BOARDS=… remotive`), `docs/boards.md` ("Remotive is the one in two minds")
- **Category:** legal
- **What:** Remotive is read by default and its listings go to paying users and to Team groups. Its API/feed terms say "Displaying our jobs in order to collect signups/email addresses to show a listing constitutes a breach of our terms of services. We offer a private, paid-for API". Its Terms of Use (rev. March 2026, §8) forbid to "Scrape, crawl, or use automated means to access the Site or extract data without our written permission", to "redistribute, publish, or make available to any third party any job listings … posting to social media, forums, **messaging groups**, or other platforms", and to use listings "for any commercial purpose, including operating a competing service". Remotive itself sells job alerts to job seekers (§2b), so the bot competes with it directly.
- **Scenario:** the bot opens paid plans and Team groups; a Remotive listing is delivered to a paying user or into a group chat → a plain breach of three clauses; Remotive terminates access or sends a takedown to the owner. The decision itself says the reading "has to be weighed again before the bot charges anyone" — that moment is this launch.
- **Evidence:** remotive.com/remote-jobs/api and github.com/remotive-com/remote-jobs-api ("Terms of Services"); remotive.com/terms-of-use §8 (quoted above). Value lost by dropping it is small: docs/boards.md measures "a handful a week".
- **Fix:** before charging anyone, take `remotive` out of the default `BOARDS` (code default, `.env.example`, production `.env`) unless Remotive grants written permission or its paid API is bought. Effort: S.
- **Confidence:** high (terms read 2026-11-20)
- **Decision:** decisions.md "Remotive is read through its RSS feed, four times a day at most" — it explicitly defers the call to "before the bot charges for anything"; the paid launch and Team groups ("messaging groups") make it a breach, not a reading.

### R07-002 [P1] Reddit content is resold through an unlicensed archive; Reddit's terms call a subscription service commercial use that needs a contract
- **Where:** `src/tgparser/sources/reddit/` as a whole; `docs/reddit.md:10-16`
- **Category:** legal
- **What:** Every Reddit post the bot delivers is read from Arctic Shift and re-sent, its full text quoted on the card (`render` → `_quote`) with the author's handle, to users who pay for a subscription. Reddit's User Agreement §3 forbids, without written agreement, to "distribute … or otherwise commercially exploit the Services or Content" and §7 to "access, search, or collect data from the Services by any means (automated or otherwise)" outside its terms; its Developer Platform help lists "Subscription services" and "Free product features available for upsell" as commercial use requiring "our permission, and we'll require a contract"; its Public Content Policy: "talk to us if you have commercial purposes in mind", and licensees may not keep displaying content its author deleted. Arctic Shift's repository and API carry no licence at all. Reddit sued commercial scrapers in October 2025.
- **Scenario:** the bot charges users; Reddit (or Arctic Shift, whose User-Agent names this repository) notices a commercial consumer → a cease-and-desist to the owner, or the archive blocks the client; one of the main sources stops at once, possibly with a demand to delete stored posts.
- **Evidence:** redditinc.com/policies/user-agreement (§3, §7, rev. 2026-05-26); support.reddithelp.com "Developer Platform & Accessing Reddit Data" (commercial use list); "Public Content Policy" (updated 2026-10-06); github.com/ArthurHeitmann/arctic_shift (no licence). docs/reddit.md already says "Reddit's terms do not bless third-party archives", but no decision weighs this for a paid product.
- **Fix:** an owner decision before launch: (a) ask Reddit for permission / a data agreement, (b) keep reading but stop quoting the post's text on the card (title + link only, which also respects later deletions), and/or (c) accept the risk knowingly and write it into decisions.md with the fallback (`/off reddit`). Put a real contact in `REDDIT_USER_AGENT`. Effort: S for (b)/(c), L for (a).
- **Confidence:** high (that the terms say this); plausible (that it is enforced against a bot this size)
- **Decision:** none found in decisions.md for Reddit's terms; docs/reddit.md acknowledges the risk only for availability.

### R07-003 [P2] Hacker News and CryptoJobsList content is resold without the permission their terms ask for commercial use
- **Where:** `src/tgparser/sources/hn/`, `src/tgparser/sources/boards/boards.py:89-98` (`cryptojobslist`)
- **Category:** legal
- **What:** YC's Terms of Use (which cover news.ycombinator.com; the Algolia API publishes no data licence of its own) say "Except as expressly authorized by Y Combinator, you agree not to modify, copy, frame, scrape, rent, lease, loan, sell, distribute or create derivative works based on the Site or the Site Content", and bar commercial reproduction. CryptoJobsList's API page: "Most integrations that link back to CryptoJobsList job pages are free. High-volume or commercial use is priced individually"; its keys are "for public projects". The bot reads CJL's public RSS (no stated terms) and sells access to the cards.
- **Scenario:** a paid bot quotes HN comments and CJL listings in full; either owner objects → takedown request. Risk lower than R07-001/002: HN's "Who is hiring?" posts are written to be spread, and CJL advertises "Telegram and Discord bots" as a use it supports.
- **Evidence:** ycombinator.com/legal (quoted in HN item 46083618); cryptojobslist.com/api-access FAQ; hn.algolia.com/api (rate limit only).
- **Fix:** write to CryptoJobsList (their form exists for this: "describe your project … we will follow up with terms") and to api@ycombinator.com, or record the accepted risk in decisions.md. Effort: S.
- **Confidence:** high (terms); plausible (enforcement)

### R07-004 [P2] An archive backfill older than six hours is never read, and nothing counts or alerts it
- **Where:** `src/tgparser/sources/reddit/adapter.py:97-104` (`SWEEP_DEPTH`), `:721-759` (`_read`), `:663-664`
- **Category:** reliability
- **What:** A subreddit's cursor goes to `min(now, frontier)` and the hourly sweep reads only `SWEEP_DEPTH` (6 h) behind it. When Arctic Shift's own ingest stops and comes back live first, filling the gap later (the case the sweep exists for, per docs/reddit.md), every post it backfills more than 6 h after the round that passed it is behind every cursor for good: not delivered, not journalled, not counted as `gap`, not alerted. The core rule is "a loss that cannot be avoided is counted in /stats and alerted".
- **Scenario:** the archive's ingest is down 10 h overnight, resumes live, and backfills the night 8 h later → that night's r/forhire orders never reach anyone, and `/status` shows nothing wrong once the frontier is current.
- **Evidence:** repro `…/scratchpad/r07/repro_reddit_backfill.py`, output:
  `round 2 (a sweep) delivered: []` · `asked from: 21600 s back (SWEEP_DEPTH = 21600)` · `gap/lost counters grew: {'gap': 0, 'late': 0, 'fresh': 0}` · `alerts: []` · `journal rows for gap0: None`. Whether the real archive backfills live-first is not known (that part is plausible); the silent loss given it is reproduced.
- **Fix:** remember (in `reddit_*` state) since when the frontier lagged more than `FRONTIER_LAG`; while that stretch is younger than `REDDIT_MAX_AGE`, make the hourly sweep reach back to its start, and when it ages out unread say so in `/status`. Effort: M.
- **Confidence:** reproduced (the silent loss); plausible (the trigger)

### R07-005 [P2] A failed admin alert is never retried, though the sources' code and docs say it is
- **Where:** `src/tgparser/delivery/telegram.py:1680-1693` (`alert`), `:1616-1646` (`_send`); `src/tgparser/sources/boards/adapter.py:445-452` (`_tell_failing`), `:473-476` (`_tell_lost`), `:502-504` (`_check_quiet`); `src/tgparser/sources/reddit/adapter.py:915-940` (`_alert_lost`, `_tell`)
- **Category:** reliability
- **What:** `delivery.alert` catches every exception per admin (and `_send` already swallows `TelegramBadRequest`/`Forbidden`) and returns normally, so `notify.alert` never raises. Every source-side "could not be sent, try again" branch is dead: boards' `unflag(board, "told"/"alerted")` never runs; Reddit's "alerts that cannot be sent go to the log whole" fires only on the 60 s timeout; `_alert_lost` calls `reddit_store.told()` and deletes the loss rows whether the message arrived or not; boards' `_tell_lost` has no retry at all although docs/boards.md says "A failed alert — Telegram down — is taken back and sent with the next read".
- **Scenario:** Telegram answers 5xx / a network error / a 400 while a source reports a loss, a refused web3.career key or a quiet board → the alert is gone, its flag says "told", the `reddit_lost` row is deleted; the log has only "alert to X failed", without the text.
- **Evidence:** `telegram.py:1689-1693` `for user_id in ADMINS: try: await _send(user_id, 0, text) except Exception: log.exception("alert to %s failed", user_id)`. Mitigation: the loss itself is logged at `error` once when it happens (`reddit/adapter.py:711`, `boards/adapter.py:464` with up to five URLs).
- **Fix:** make `alert` report whether at least one admin got it (return a bool, or raise when none did) and log the text when none did; let the sources' existing retry branches use it; add the retry to `_tell_lost` or correct boards.md. Effort: S. (Belongs with R04 too.)
- **Confidence:** high

### R07-006 [P2] A response is read into memory with no size limit from Arctic Shift and Algolia
- **Where:** `src/tgparser/sources/reddit/arctic.py:269-271` (`_attempt`: `body = await resp.text()`), `src/tgparser/sources/hn/api.py:217-218`
- **Category:** reliability
- **What:** Both clients read the whole body before looking at it; aiohttp has no default cap on a client body, and only the 30 s total timeout bounds it. The boards' client caps at 8 MB (`feeds.MAX_BYTES`, streamed) — the other two do not. Timeouts themselves are fine: every session has `ClientTimeout(total=…)` (30 s, 30 s, 60 s), so a response that never ends is cut.
- **Scenario:** a broken or hostile upstream (a CDN error page looping, a misconfigured proxy, a compromised archive) streams hundreds of MB in 30 s → the bot's process (one process for every source and the bot) is OOM-killed on a small VPS, systemd restarts it, the next round asks again → a restart loop of the whole product. Unlikely trigger, catastrophic outcome, hence P2.
- **Evidence:** code as quoted; compare `feeds.py:648-654`.
- **Fix:** read with `resp.content.iter_chunked` up to a cap (Arctic Shift: 100 posts × ~3 KB → 2 MB is generous; Algolia: 1000 hits → ~5 MB) and fail as `notjson` beyond it. Effort: S.
- **Confidence:** plausible

### R07-007 [P3] Board text cleaning is quadratic on hostile descriptions and runs on the event loop
- **Where:** `src/tgparser/sources/boards/feeds.py:132` (`_ITEM`), `:133-135` (`_BREAK`), `:155-158` (`_APPLY_HERE`), `:170-172` (`_REMOTEOK_TAG`); `Client.read` calls `reader(body)` synchronously (`feeds.py:614`)
- **Category:** performance
- **What:** `_drop_code` was rewritten precisely so that "a hostile feed's 160 KB would [not] hold the event loop for seconds", but four other patterns have the same shape: `<li\b[^>]*>`, the `_BREAK` alternation and `Please mention the word\b.*?…` (DOTALL) rescan to the end from every unclosed start. The whole answer is parsed on every read, before the ledger drops what was seen, so one listing keeps costing this for the month it stays up.
- **Scenario:** an employer's 40 000-character description (the size docs/boards.md says descriptions reach) made of `<li` or of the Remote OK sign-off phrase → 0.7–0.8 s per listing per read; a whole answer of them → 62 s with the loop blocked: Telegram polling, the outbox and every other source stall, and in-flight HTTP timers fire late.
- **Evidence:** repro `…/scratchpad/r07/regex_perf.py`: `remoteok-tag x many (39984 chars): 0.66s`, `apply-here x many: 0.36s`, `li x many (39999 chars): 0.83s`, `100 listings x remoteok-tag: 62.20s`.
- **Fix:** bound the scans (`<li\b[^<>]*>`, `[^<>]` in `_BREAK`, a length limit or `[^<]{0,500}?` in `_REMOTEOK_TAG`/`_APPLY_HERE`), cap a description's length before cleaning (stage 2 reads 4000 chars), and run `reader(body)` in `asyncio.to_thread`. Effort: S.
- **Confidence:** reproduced

### R07-008 [P3] HN's read position is in memory: a process down longer than HN_MAX_AGE loses comments silently
- **Where:** `src/tgparser/sources/hn/adapter.py:165-167` (`_asked`), `:365-370`; `src/tgparser/sources/hn/store.py:1-12`
- **Category:** reliability
- **What:** The gap check compares with `_asked`, which lives on the `HNSource` object: it survives `/off`–`/on` and supervisor restarts, not a process restart. After a restart the first poll reads back `HN_MAX_AGE` and says nothing about what is older. docs/hn.md says "A reader stopped longer than that — `/off`, or down — … is counted … logged and alerted"; sources/CLAUDE.md says HN "counts and alerts what it skipped".
- **Scenario:** the VPS is down four days (or the deploy gate keeps failing and the bot is stopped) → the day of HN comments before the last three is never read, with no `gap` and no alert. Reddit (`reddit_cursor`) and the boards (`board_state.last_ok`) persist theirs.
- **Evidence:** `build()` returns a fresh `HNSource()`; `_since` with no `_asked` returns `now - MAX_AGE` and `unread` is empty.
- **Fix:** keep the last clean poll's time in `hn_store` (one row) and compare with it at the first poll. Effort: S.
- **Confidence:** high

### R07-009 [P3] One malformed archive answer stops every subreddit, every round
- **Where:** `src/tgparser/sources/reddit/arctic.py:106-137` (`row`), `:181-184` (`posts`), `:201-207` (`newest`)
- **Category:** reliability
- **What:** `row()` runs outside the error handling: a `null` in `data` raises `AttributeError`, and `created_utc: Infinity` (Python's `json` accepts it) raises `OverflowError` in `int(created)` — in `row()` and in `newest()`. Neither is an `ArchiveError`, so it escapes `_read`, the `TaskGroup` cancels every other subreddit's read, and the supervisor restarts the source; the same answer comes back next round. `_take`'s `try` around `normalize` is too late to help. (The boards' `when()` already guards exactly this: "JSON has an Infinity".)
- **Scenario:** the archive changes its schema or serves one corrupt row for one subreddit → the round fails, the subreddits still being read are cancelled, the round is no heartbeat and the source is restarted with backoff, every round while the row is in the answer; the crash alert does come, so it is loud, not silent.
- **Evidence:** repro `…/scratchpad/r07/repro_reddit_row.py`: `{"data":[null]} -> AttributeError`, `{"data":[{"id":"a","created_utc":Infinity}]} -> OverflowError cannot convert float infinity to integer`, `round raised: ExceptionGroup ['AttributeError']` (r/good's post got through only because its task finished first).
- **Fix:** in `posts()`/`by_ids()` skip (and count) non-dict items; read numbers with a guard like `feeds.when`. Effort: S.
- **Confidence:** reproduced

### R07-010 [P3] A post that fails to parse is logged and skipped, not counted or journalled
- **Where:** `src/tgparser/sources/reddit/adapter.py:763-767` (`_take`), `:851-857` (`_recheck`); `src/tgparser/sources/hn/adapter.py:350-354`
- **Category:** reliability
- **What:** `normalize` raising is `log.exception(...)` and the cursor moves past the post. The boards count the same case (`unreadable`, shown in `/stats boards`); Reddit and HN leave only a log line, so `/stats` cannot show it.
- **Scenario:** a field in an unexpected shape on some posts → those orders vanish with a traceback in the log and nothing in `/stats` or `/status`.
- **Fix:** count it (`store.bump_platform(NAME, "unreadable")`) and label it in `OPS_LABELS`. Effort: S.
- **Confidence:** high

### R07-011 [P3] Remotive's retries can break its "more than 2x per minute will be blocked"
- **Where:** `src/tgparser/sources/boards/feeds.py:44-50, 606-629` (`RETRIES = 2`, `RETRY_BASE = 10.0`)
- **Category:** legal / ops
- **What:** A failed read of any board is retried twice ~10 s and ~20 s apart: three requests to Remotive inside ~30 s, against "excessive requests (more than 2x per minute) will be blocked" and "max. 4 times a day" (each retry is a request). Only on a failure (5xx, timeout, `notfeed`), so rare.
- **Fix:** a per-board retry policy (`Board.retries`, 0 for Remotive) — moot if R07-001 drops Remotive. Effort: S.
- **Confidence:** high

### R07-012 [P3] Hashtag Web3's "must not alter salary numbers … or invent nonexistent job requirements" meets an LLM-written card
- **Where:** `src/tgparser/delivery/telegram.py:316-337` (`_pay`), `render` (title, gist, stack from stage 2)
- **Category:** legal
- **What:** Hashtag Web3's terms allow commercial display with attribution and a deep link (both done: «📋 Доски вакансий · Hashtag Web3» and the hashtagweb3.com short link), and §6 adds that agents "must not alter salary numbers … or invent nonexistent job requirements". The card's pay, title, gist and stack are stage 2's retelling, in Russian; a model error is an altered salary or an invented requirement on a card that names Hashtag Web3 as its source. docs/boards.md accepts this ("the link carries the original").
- **Fix:** for board listings, take the pay line from `Listing.salary` verbatim when the board gives one, and keep the quoted original on the card. Effort: S.
- **Confidence:** plausible

### R07-013 [P3] `hnprobe.py` dies with a traceback on a network error
- **Where:** `scripts/hnprobe.py:43-49`
- **Category:** ops
- **What:** `boardprobe.py` catches `BoardError` per board and prints it; `hnprobe.py` lets `HNError` out of `asyncio.run`, so a blocked host prints 30 lines of traceback after three tries (~30 s).
- **Fix:** catch `HNError` per thread and print it, as boardprobe does. Effort: S.
- **Confidence:** reproduced (this session: `HNError: giving up after 3 attempts: ClientHttpProxyError: 403`)

### R07-014 [P3] A board's changed terms go unnoticed, though one of them sends its terms in every answer
- **Where:** `src/tgparser/sources/boards/feeds.py:421-429` (`remoteok`: the `legal` element is dropped)
- **Category:** legal / ops
- **What:** Every condition the bot keeps for a board was read by hand on 2026-11-18 and is now code (`boards.py` comments, docs/boards.md). Remote OK puts its "API Terms of Service" into the first element of every answer, and the reader throws it away; Remotive's API answer has a `0-legal-notice`. A board that tightens its terms (Remotive's Terms of Use were revised in March 2026; what changed is not recorded anywhere here) is read on under the old reading until someone looks again.
- **Fix:** keep a hash of Remote OK's `legal` text in `board_state` and alert the admins when it changes; put a dated "terms last checked" line per board in boards.md and re-check them before each pricing change. Effort: S.
- **Confidence:** high

## Checked and found sound

- **Timeouts.** Every client sets `aiohttp.ClientTimeout(total=…)`: Arctic Shift 30 s (including `/add`'s own `Archive`), Algolia 30 s, boards 60 s — aiohttp's 5-minute default is never in force; a response that never ends is cut at the total.
- **Retries and backoff.** 408/429/5xx/timeouts/dropped connections/a 200 that is not the expected shape are transient everywhere; any other 4xx is fatal and not retried. `Retry-After` (and Arctic Shift's `X-RateLimit-Reset`, which its README confirms is "seconds until reset") is honoured, negative values clamped, infinite/huge ones capped (`OWE_MAX` 1 h, `HOLD_MAX` 1 day), a NaN falls back to the default delay. Arctic Shift's named waits and its 422 "slow down" are shared by every request in flight (`_owe`/`_turn`).
- **Redirects.** The keyed board (web3.career) is read with `allow_redirects=False`, so the token never follows a redirect and a key refusal is a `BoardFatal`, alerted; `Location` and every error text are scrubbed of the token, percent-encoded forms included (`scrub`). Keyless boards follow redirects; an HTML page at the end is `notfeed`, retried, alerted after 6 h.
- **Cursors move only after the sink has the post.** Reddit moves `reddit_cursor` after `_read` returned (every `sink` awaited), never backwards (`MAX(...)`), and a loss row is written in the same transaction as the move. HN sets `_asked` after the whole answer was handed over. Boards write `board_seen`, `last_ok` and the validators only after the loop; a sink that raises leaves the answer to be handed over again (tests `…a_sink_that_breaks_leaves_nothing_unread` for HN and boards).
- **Pagination.** Arctic Shift's exclusive `after` is re-asked from the last post's second minus one, with a seen-id set and the ledger dropping repeats; a full page with no way past it is a failure, not a skip. Algolia's 1000-hit ceiling is paged by lowering `created_at_i<=` (inclusive) with `MAX_REQUESTS` as a loop guard; a missing `nbHits` is not read as zero.
- **Back- and future-dated items.** Reddit: 10-min look back + hourly 6-h sweep for late archiving, a cursor ahead of the clock by >5 min is reset, posts older than `max(added, now-MAX_AGE)` are dropped before the sink. Boards: a future date is clamped to now; an old listing is `before_added`, `listed_late` or `too_old` (a loss, counted and alerted); a board that turned over whole is a `gap`. HN: 12-h overlap for Algolia's indexing lag.
- **Long outage of Arctic Shift's API (a day).** Cursors hold, the round reads no subreddit without the frontier, the stale alert comes after 1 h with the deadline (`oldest + REDDIT_MAX_AGE`), a second alert when posts start to age out, and on return each subreddit catches up 1000 posts a round; anything older than `REDDIT_MAX_AGE` is written to `reddit_lost`, counted and alerted with its times. (The silent case is R07-004: the archive's own late backfill.)
- **Edited/deleted items.** Reddit posts hidden at archiving (`removed_by_category`, `[removed]`) are journalled once as `skipped/removed` and looked up again ~49 h later; a post approved later is delivered then, author-deleted ones are never looked up. HN skips replies and `[flagged]/[dead]/[deleted]`. Edits after delivery are not followed (by design).
- **XML.** `ET.fromstring` with this Python (3.13.18, expat 2.9.0): billion laughs and a quadratic blow-up are refused ("limit on input amplification factor"), an external general entity is "undefined entity", an external DTD is not fetched; a Latin-1 declared feed decodes right. Repro: `…/scratchpad/r07/xmlbomb.py`. A `javascript:` link parses, but `_open_link` puts only `http(s)` links on a card button.
- **HTML and encodings.** Tags are stripped before entities are unescaped in HN's and the boards' `plain` (so "budget &lt;$500" survives); `<script>/<style>/<!--` are cut by a linear scan; Remote OK's double-encoded UTF-8 is mended; its base64 IP tag is cut both by its sentence and by any `R…` that decodes to an IP. The card escapes everything it quotes.
- **Remote OK's terms** ("link back … to the URL on Remote OK and mention Remote OK as a source", no logo): the card names «Remote OK» (`_where`) and its button opens the listing's remoteok.com URL; no logo is used. Every card of every plan carries both — no plan hides the link (`users.allows` has no such switch).
- **web3.career's terms** (link via `apply_url`, unmodified, no tracking added, token private): `apply_url` is the only link, a listing without one is skipped, nothing downstream rewrites URLs (no normalisation in `core/` or `delivery/`), the token is never logged.
- **Hashtag Web3's** 120 requests/min, honest User-Agent, backoff with jitter (`random.uniform(0.8, 1.2)`), attribution and deep link: met.
- **Arctic Shift's** "a couple of requests per second": `PARALLEL=2`, `REQUEST_GAP=0.5`, 429 shared; **Algolia's** 10 000/h: ~36/h used.
- **A deploy does not re-read a rate-limited board early**: `board_state.last_read` is written before each request and `_due` uses it, so Remotive stays at four a day across pushes to `main`.
- **Gap/quiet/failure alerts are once per spell and survive restarts** (`board_state.told/alerted`, `hn_missing`).
- **Time passing.** HN's months, its "missing from the 5th" check and a thread posted on the 30th for the next month are all UTC and by the title's month (no DST exposure); Reddit's and the boards' windows are epoch arithmetic; `board_seen` is pruned a month after a listing left the feed, `reddit_held` once a post is older than `REDDIT_MAX_AGE`, `hn_missing` grows by a few rows a year.
- **Probes are read-only**: neither script opens the database, claims, queues or sends; boardprobe never prints the key.

## Questions for the owner

- Remotive (R07-001): drop it before the paid launch, or ask Remotive for written permission / its paid API?
- Reddit (R07-002): ask Reddit for a data agreement, cut the quoted post text from Reddit cards, or launch knowing the risk? Which of these goes into decisions.md?
- HN and CryptoJobsList (R07-003): write to them first, or accept the risk on the record?
- Should `REDDIT_USER_AGENT` (and the hard-coded HN/boards User-Agent) carry a real contact e-mail? Arctic Shift and Hashtag Web3 both ask to be able to reach the caller; the GitHub URL in it only helps if that repository is public.

## Noticed outside my scope

- `delivery.alert` never reports failure, so no caller can retry an alert, and a failed one is logged without its text (R04/R08; detailed in R07-005).
- Reddit's Public Content Policy forbids licensees to keep displaying content its author deleted; the bot keeps every order's full text (orders, journal, `/last`) with no deletion path (R12).
- HN "Freelancer? Seeking freelancer?" and "Who is hiring?" posts quote personal e-mail addresses on cards sent to paying users (R12).
