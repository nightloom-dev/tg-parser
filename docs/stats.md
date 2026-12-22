# Stats and the daily recap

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
| `maybe` | became a new tier-B card: doubtful, stored and sent to nobody, drawn by `/last` |
| `vacancies` | became a new tier-V card: a vacancy, the section of staff jobs |
| `hidden` | older days only: of `orders`, `maybe` and `vacancies`, the ones an older version's filter stored and sent nowhere. Nothing counts it now, and the days before still show it |
| `empty` | stage 2 filled in no title, stack or description, so the card was made of the post's own text; also counted as the card or duplicate it became (see [The two gates](pipeline.md#the-two-gates)) |
| `no_niche` | a guard that should read zero: a new card stored with no niche of the catalog, which reaches nobody; also counted as the card it became, and logged as an error. Stage 2 takes no answer without a niche and asks the next model instead (see [What is read out of a post](pipeline.md#what-is-read-out-of-a-post)) |
| `replies` | older days only: the cards an older version drafted a first message to the client for. Nothing counts it now, and the days before still show it |
| `pitched` | a user pressed «Отписал» on it: one per mark, so two users who wrote to the same client are two — filed on the day the order arrived, not the day of the tap, and taken back if the mark is |
| `dupes` | collapsed into an order already seen — reposted, or found elsewhere |
| `blocked` | its author was blocked with «Блок» or `/block`: never read — stopped at the sink, or dropped on its way through the pipeline if it was queued before the block |
| `dropped` | stage 2 found no offer of work at all |
| `unparsed` | stage 2 struck out on it: its request kept failing while the model answered others (still queued, tried every 6 h) |
| `failed` | was an order, and the card never reached a destination; only the mailbox's old direct path counted this, and older days keep what it did |
| `undelivered` | a card the outbox gave up on, one per user it failed for, on the day it did: refused by Telegram as it was, or tried six times over about an hour (see [the outbox](bot.md#users-setup-settings-and-who-gets-cards)) |
| `rej:<reason>` | why it was refused — stage 2's reason (`not_niche`, `ad`, `self_promo`, `digest`, `no_task`, `closed`, `no_pay`; see [The two gates](pipeline.md#the-two-gates)), one the code counts on its own — `no_niche`, every model let the post through and none named a niche of the catalog, and `unknown`, a reason the code does not know, whatever the model wrote (its words are in the journal's `stage2.raw`, so the counters stay a short list) — each labelled in Russian, or the mailbox's header verdict. Older days also hold `not_dev`, what `not_niche` was called while development was the only niche, and `vacancy` and `title_only`, a staff vacancy turned away — any, or one that was only a title — before vacancies were a section; `/stats` still labels them, as an old reason |

`failed` and `undelivered` are deliberately not `dropped`: those above them
were never orders, these were and were lost on the way out, and counting the two together is how an
outage hides inside a healthy-looking "мимо" column. `unparsed` is kept apart
for the same reason: nobody knows whether those were orders.

Stage 1 batches messages from *different* sources — different platforms,
even — into one request, so the cheap model is billed per request but counted
per message; per-source request counts would be meaningless. The gap between `cheap` and `passed` is what the batching
saves; the gap between `smart` and `orders` is what the classifier lets through
by design, since it is tuned for recall.

Some numbers belong to a platform and to none of its feeds: what Reddit's calls
cost is the platform's, and a failed IMAP login is no forum's. Those go
into the same table under the bare platform name — `reddit`, `mail`, no colon —
through `store.bump_platform`, and every per-feed report leaves them out:

| Platform | Metric | Meaning |
|---|---|---|
| `reddit` | `poll`, `poll_fail`, `requests` | reads of a subreddit, the ones that failed, and calls to Monid, `/add` checks included. With the archive reader a poll is a round over all of them, and `poll_fail` one that left a subreddit unread |
| `reddit` | `usd_micro` | what the calls cost, in millionths of a dollar; shown in dollars. What `DAILY_BUDGET_USD` is held against |
| `reddit` | `err:<kind>` | every failed request by what it was — the provider's: `5xx`, `408`, `failed` (a run that ended so), `busy` (its 429), `refused` (its other 4xx), `notjson`; Monid's own: `429`, `monid` (a 5xx), `timeout`, `net`, `slow` (a run not finished in a minute), `price` (over `maxCost`), `fatal`; and `missing`, nothing found where something was to be — retries and `/add` checks included. For the archive `busy` was its 422 |
| `reddit` | `fetched`, `fresh` | posts received, read twice included, and new posts queued |
| `reddit` | `stale`, `off` | posts new by their id and too old to be news (why, in the journal), and subreddits switched off after three times not found. The Atom reader counted `stale` too |
| `reddit` | `late` | the archive reader's: new posts written before their subreddit's cursor: ones the archive read only after the subreddit was read past them, found by the ten-minute look back or the hourly six-hour sweep |
| `reddit` | `removed`, `approved` | posts Reddit hid when they were read, journalled once each, and, the archive reader's, hidden ones delivered after a moderator approved them |
| `reddit` | `foreign` | posts given for another subreddit than the one asked for; not read |
| `reddit` | `gap` | subreddits that lost posts written between two reads: more than three pages of them, or older than `REDDIT_MAX_AGE` when read again; alerted every time, with the times |
| `reddit` | `pages`, `short`, `jobs_pass`, `jobs_fail`, `jobs_late` | the Atom reader's, kept for the days it counted them: pages read, a listing that turned over faster than it was read, and the job subreddits' narrow feed |
| `hn` | `poll`, `poll_fail` | polls made, and the ones that came back with nothing |
| `hn` | `err:<kind>` | every failed request by what it was — `429`, `5xx`, `timeout`, `net`, `notjson`, `fatal` — retries included |
| `hn` | `fetched`, `fresh` | comments received, replies included, and new posts queued |
| `hn` | `no_thread` | a thread in `HN_THREADS` with no story this month by the 5th; alerted once a month |
| `boards` | `poll`, `poll_fail` | reads of a board, and the ones that failed |
| `boards` | `err:<kind>` | every failed request by what it was — `429`, `5xx`, `timeout`, `net`, `notfeed`, `antibot` (a Cloudflare check), `fatal`, `redirect` (a keyed read sent elsewhere: the key refused), `parse` (an answer with no entry that reads as a listing), `error` (a bug in reading) — retries included |
| `boards` | `unchanged`, `fetched`, `fresh`, `old` | reads the board answered "not modified", listings received, new ones queued, and new ones too old to be news by design: up before the board was first read, or undated on its first read (`before_added`), or listed late under an older date (`listed_late`) |
| `boards` | `lost`, `gap`, `unreadable` | the losses, each alerted: listings shown too late to be read (`too_old`), reads that found the board's whole answer new — what scrolled past in between was never read — and entries of an answer that read as no listing (no id, title or link) |
| `boards` | `quiet` | a board with nothing new for longer than its `quiet`; alerted once per quiet spell |
| `mail` | `cycle`, `cycle_fail`, `err:imap`, `err:other` | mailbox cycles, and why the failed ones failed |
| `mail` | `letters`, `foreign`, `li_off` | every letter handled, the ones from no watched forum, and LinkedIn alerts left unread by `MAIL_LINKEDIN=0` |
| `mail` | `too_big` | letters over a megabyte, of which only the first megabyte was fetched and read; a line in `/status` |

Users are counted under the process-wide key too, as `user:<what>`, read
by `store.user_stats`, on the day it happened — counted where the flag
changes (`store.set_flag`, `store.resume`), so nothing else has to remember
to: `user:paused` and `user:stopped`, a user who paused or stopped the bot;
`user:resumed`, one who turned the feed back on after either — `/resume`,
«Включить ленту», `/start` after `/stop` — once per return, whichever it
undid; and `user:unreachable`, a user found to have blocked the bot, the day
Telegram first refused a message to them — counted once per user, where it
used to be an alert each. Who the users are, and in which
state, is the `users` table itself (see [bot.md](bot.md#users-setup-settings-and-who-gets-cards)).

The Team groups the same way, as `group:<what>` (`store.group_bind`,
`store.group_flags`, `store.group_migrate`): `group:bound`, a group bound
to its chat by its link; `group:removed`, the bot removed from a group whose
feed went there; `group:muted`, its right to write taken away;
`group:back`, either undone; and `group:moved`, a group Telegram made a
supergroup under a new id. Each once per change, read by
`store.group_counts` (see [bot.md](bot.md#team-a-feed-into-a-group)).

The outbox is counted there too, read by `store.delivery_stats` and shown in
`/status`: `delivery:lost` is every message it gave up on, a card or not, and
`delivery:skipped` every one it dropped unsent because its reader no longer
gets it — blocked the bot, paused, stopped, banned, erased — or its order is
gone.

So is **how long a card took**, from its post's own time (`posted_at`) to the
reader's chat: `lag:<place>:<bucket>`, one per card delivered, on the day it
was, written in the transaction that records the delivery
(`store.record_delivery`, `telegram._lag`). The place is the one a user's
numbers file a card under (`telegram`, `reddit`, `hn`, `linkedin`, `mail`);
the bucket is the first it fits of `1m`, `5m`, `15m`, `1h`, `6h` and `late`
(`store.LAG_BUCKETS`). One card to five hundred readers is five hundred
counts: the number is what readers lived through, queue included. The first
cards after setup are not counted — they are a day old on purpose — nor are
the cards of a plan that holds them back (Free's two hours,
[billing.md](billing.md#the-default-plans-limits)), whose lag is the plan's,
nor a post whose time is missing or not a time. `store.lag_stats` reads them.

And **the users' own commands as they are sent**, `cmd:<name>`
(`store.count_command`, in `account.Gate`): `/start`, `/settings`, `/me`,
`/tariff`, `/pause`, `/resume`, `/stop`, `/help`, in a DM, from anyone not banned. An
admin's command, a mistyped one and free text are not counted.

Each user's own numbers are kept apart, in `user_days` (user, day, kind),
never pruned: `cards`, `cards:<section>`, `cards:niche:<niche>` and
`cards:src:<place>` for every card delivered to them, `pitched` the same four
ways for every «Отписал» they pressed, on the day of the tap, `used`, 1
on a day they wrote to the bot or tapped a button, and `capped`, a card
their plan's daily limit kept from them, on the day it would have arrived
(counted, and not shown anywhere yet). A Team group's numbers are kept the
same way under its chat id, which is negative: `cards` and the rest for
every card sent into it, and `took`, a «🙋 Беру» pressed on one of its
cards, on the day it was taken — and taken off that day again when it is
let go, so `took` is the cards taken and still held. They are the group's,
never its owner's: one group's «Беру» is any of its members', and the
owner's own numbers are what they read themselves. Everything that reads
people's numbers together — the product block's table, the spread, the
flooded — reads `user_id > 0` only (`store._PEOPLE`), and a group's are
read by `store.group_counts`. A card counts under the
post's niches that are the user's own, or all of the post's when none are.
The place is where the post came from, as a user would say it
(`telegram._place`, named in `texts.PLACES`): `telegram`, `reddit`, `hn`,
`boards` for a job board, `linkedin` for a LinkedIn alert, `mail` for a
forum's letters («Форумы») — counted since it was added, so older days have
the cards and no places.
`store.user_numbers` reads one user's, and `store.all_user_numbers`
everyone's together, for the product block below. Since the table is never
pruned and its key starts with the user, everything that reads everyone's
numbers over some days (the product block, the recap, `/users`) goes through
the index `user_days_day` (day, kind, user_id, n), so its cost follows the days
asked for, not every day the bot has run; `test_the_owners_numbers_read_user_days_by_the_day`
holds each of those reads to it with `EXPLAIN QUERY PLAN`.

**A person erased** with `/forget` ([bot.md](bot.md#personal-data-and-a-request-to-erase-it))
takes their row of `users` and their own numbers with them, past days
included, and leaves every counter of `stats` as it was: those are counts and
name nobody — the feeds' `pitched` and `undelivered`, `user:*`, `cmd:*`,
`lag:*`, `delivery:*`. So the numbers read from `users` and `user_days` lose
them as if they had never come: the users and their states, «карточка пришла» and
«сами заходили», the cards and marks of the product block, the spread, the
setup funnel, the cohorts and `/users топ`; a banned one stays counted, among
the banned. What was still owed to them is counted `delivery:skipped` that
day; an order they had says «получили» one fewer in `/last`, and a card given
up on for them leaves its «не доставлено». A Team group erased with them
leaves the groups' line, its cards and «Беру» with it; a «Беру» they had in
someone else's group is taken off that group's `took`, as letting it go would.

**`/me`** (`account.own_numbers`, `texts.me_html`) shows a user theirs — and
`/user` the same to an admin:

* first, when the feed is off, that it is paused or stopped, with the button
  that turns it on: someone who opens their numbers to see why nothing comes
  reads the reason before the numbers;
* «Карточек пришло», a line a range — today, the last 7 and 30 days, «За всё
  время» — each with the cards and, when there are any, the user's own marks
  («📨 Отклики: 5 (21%)»). The share is said only of `texts.ME_SHARE_FROM`
  (20) cards or more, and never of more marks than cards — a mark counts on
  the day of the tap, so a range can hold more of them. A range that says no
  more than the one before it is left out: the month of someone who came
  this week, «За всё время» of someone who came this month;
* one range broken down — the week, or the month when the week had nothing:
  the cards by section, each with its marks («📝 Заказы 18 (📨 4)»), by
  niche, and by where they came from; a line saying that a card can be in
  two niches when the niches add up to more than the cards;
* to someone who got cards and never pressed «Отписал», what the button is
  for;
* **what their filters kept from them** over the last 7 days
  (`texts.KEPT_DAYS`): of the posts in their sections and niches, how many
  each filter of their own turned away — the source left out, the budget,
  «бюджет не указан», the salary, «зарплата не указана», the work format, the
  country or currency —
  each post once, under the first it fails (`match.why_not`), each line
  opening with the icon of the part of `/settings` that changes it and
  naming what is set there («💰 бюджет ниже $300»). It is counted
  when asked, off the orders still kept, and nowhere written down: a row per
  user per post would be the one cost in the product that grows with users
  times posts. So it reaches as far back as the orders do and no further, and
  says nothing when nothing was kept back. Counting it holds the whole week
  of orders against the user's filters on the bot's one loop, so a count is
  reused for `account.KEPT_FRESH` (60 s) when the same user asks again — a
  `/me` sent over and over, or «📊 Статистика» tapped — unless their
  profiles, their plan or the places read changed meanwhile; the cards
  above it are read afresh every time.

It is a screen of the settings (`u:e:go:me`): «⚙️ Настройки» under it opens
the menu in place, and the menu's «📊 Статистика» brings it back.
`store.user_counts` reads the `users` table and `user_days` together: who
there is and in which state now, and over a range of days who joined, who
was sent a card (`cards`), who came to the bot themselves (`used`) and who
pressed «Отписал» (`pitched`).

A broadcast is counted in its own row of `broadcasts` — queued, sent,
skipped, given up on — not here; its messages given up on and dropped are
also in `delivery:lost` and `delivery:skipped` for the day.

The models are counted the same way, under the process-wide key: an answer
per model (`llm:<model>`, spelled as `MODEL_*` spells it), its tokens
(`llm-tok:<model>`), and `llm-reserve`, the answers the last model of a chain
gave. They are a request billed, not a post read — stage 1 answers for twenty
posts at once — and the report shows them as one line, "Модели: nim:… 700
(1.2M ток.) · openrouter:… 37 · резерв 37 из 737 (5%)": whether the free
models are carrying the load is the question it answers.

`/stats` reports today by default, `/stats 7` the last seven days. The first
message is the **product block**, the users and their cards over the period.
A percent is written «55%» everywhere, and is said only of a base that can
carry one: at least `MIN_BASE` (20) people or cards, and never of a part
larger than its whole; under that the block gives the count, or «-»
(`telegram._share`, `_of`). With five users a share is one person's week.

* users: how many there are, and how many joined in the period;
* now: whose feed is on, and how many are paused, stopped, unreachable or
  banned (only the states someone is in);
* over the period, **people**: how many were sent a card, how many came to
  the bot themselves — wrote or tapped — and how many pressed «Отписал». The
  three are never added into one "active" number: a card arriving is the
  bot's doing;
* over the period, **acts** («Уходы и возвраты, раз»): how many times users
  paused, stopped or blocked the bot, and turned the feed back on (`user:*`
  above) — the churn the states now cannot show; always shown, zeros
  included;
* **the setup** of those who joined in the period, when anyone did:
  «Настройка новых: закончили 22 из 40 (55%) · остановились на шаге: /start
  5 · разделы 5 · направления 3 · сводка 5» — how many finished, and for the
  rest the furthest step each saw, so the stops and the finished add up to
  the new (`store.setup_funnel`, `telegram._funnel`). The steps are
  `users.STEPS`: /start, the sections, the niches, the sub-niches, the
  summary, «Готово». A filter is no step: it is opened from the summary and
  moves nobody on. `users.reached` keeps the furthest one a user saw, written
  as each setup screen is drawn (`account.STEP_OF`, `store.setup_step`);
  going back takes nothing back, and a part of `/settings` opened after
  setup is no step. One who has set up counts as through every step whatever
  `reached` says: it is kept only since the funnel was. The step a user
  stopped at is the one `/user` names for them;
* a table of the cards delivered and the «Отписал» pressed over the period,
  and the share marked, in all, then by section and by niche (only the rows
  that have a number). A card counts under each of the reader's niches it is
  in, so the niche rows can add up to more than the total, and the
  footnote says «может быть больше», since they need not. The marks are
  counted on the day of the tap, the cards on the day of delivery: the share
  is of the period's own numbers, and «-» under `MIN_BASE` cards;
* **how the cards were shared out**: what each user who was sent any got,
  listed when they are fewer than five («Карточек у каждого из получавших
  (3 чел.): 12 · 5 · 1») and the median and the most otherwise («Карточек
  на получавшего») (`store.card_spread`, `SPREAD_LISTED`); how many were sent
  `FLOOD_PER_DAY` (50) cards or more on one day; and **«без карточек 7
  дн.»** — users whose feed is on now, was on a week ago and brought no
  card in the last seven days (`store.quiet_users`, `telegram._quiet_days`).
  The window is always those seven days, whatever the period, so a day's
  recap does not call a slow day quiet and the number is the list `/users
  тихие` names;
* **the speed of the feed**, when a card was counted: how many cards took no
  more than 5 minutes, an hour and six hours from post to reader (`lag:*`
  above), every place together and each on its own — as shares from
  `MIN_BASE` cards, as counts under it. A quiet subreddit is read every
  three hours and LinkedIn comes in a digest letter, so their rows are slower
  by what they are, and a row getting slower than itself is the thing to watch;
* **the groups** on Team, when there are any (`store.group_counts`): how
  many were bound to a chat, whose feed goes there now, the ones the bot was
  removed from or may not write in, the ones paid for and not added yet; and
  over the period the cards sent to them, the «Беру» taken and held, and how
  many times a group was bound, the bot removed, muted, let back or the group
  moved to a new id (`group:*` above). `/users` has the same line over the week;
* the users' commands sent over the period (`cmd:*` above), when any were;
* ⚠️ what was not delivered: the cards given up on (`undelivered` of the
  feeds) and any other message given up on (`delivery:lost`, less those);
  and what was dropped because its reader paused, stopped, was banned or
  blocked the bot since (`delivery:skipped`) — each only when there is any;
* a footnote saying what the block's words mean — «сами заходили», the
  share, why the niches add up to more — and where the cohorts are.

The second is the totals: with more than one platform in the period, a row per
platform — feeds, read, orders, doubtful, written to, duplicates — so the recap compares
them at a glance, then the top stack and the reject buckets. After it comes one
message per platform, in `SOURCES` order, each with every feed of that platform
in its own row. It used to be one table of 25 rows shared between platforms,
which at twenty chats and fifty subreddits showed half of neither. Three other
shapes answer the questions one table cannot:

* `/stats telegram`, `/stats reddit`, `/stats hn`, `/stats boards`, `/stats mail` — that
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
  a source died, because the days it was alive cover for it;
* `/stats когорты` (or `удержание`) — the users by the week they joined, the
  last eight (`store.cohorts`, `COHORT_WEEKS`), whatever number of days is
  asked. A week is a calendar one, Monday to Sunday, so a user stays in the
  same row from one reading to the next; the newest is the week going on,
  marked «(идёт)». For each: how many came and set up; how many **came back
  a week and a month later** — wrote to the bot or tapped a button,
  «Отписал» included, on their own days 8–14 and 29–35 (the day of `/start`
  is the first); and whose feed is on today. A card arriving is no return:
  the bot sends it whether anyone reads it. A tap on a card's link is not
  seen by the bot at all, so the real retention lies between «заходили» and
  «лента вкл.», and the footnote says so. Shares are of those who came, from
  `MIN_BASE` people; «-» stands where those days have not all passed for
  everyone of the week.

A platform's table stops at 300 rows — every subreddit Reddit's cap allows —
and says how many it left out past that; the plain-text fallback, when the rich
table is refused, is paged rather than cut. A range
longer than the order retention window says so in the footer — the counters go
back further than the orders the top-stack line is computed from.

The same
report — product block first — is pushed to the admins (`ADMIN_IDS`) and to
nobody else at `RECAP_HOUR` in `RECAP_TZ`, covering the previous full day: a
user's own numbers are `/me`'s. It goes straight to each admin
(`telegram.send_recap`), not through the outbox: they are a handful, and a
few messages a day each is nothing to Telegram's limits. The send is
claimed atomically per day, so restarting inside the recap hour cannot resend it.

Counters are keyed by day and never pruned (a handful of rows per source per day),
unlike `seen`, `orders` and `deliveries`, which `prune_seen` drops after a week
— or after `DEDUP_WINDOW` or `DEDUP_HASH_WINDOW`, if either is set longer, because dedup cannot match
against an order that is no longer there. That horizon also means the top-stack
line in a long `/stats` range only reflects orders still on disk.

Each message of the report is sent with `sendRichMessage`: a heading, the
totals — the funnel in one line, what stayed out of the feeds by design
(reposts, blocked authors, the drop gate) in the next, and what may have been
lost (no verdict, not delivered) marked ⚠️ in a third, when there is any — the tables,
the reject reasons and the platform's own counters as two-column tables, the
models collapsed under their total, and a footer. If the server rejects it,
delivery falls back to plain text with the same numbers; so does every rich
command, its lines recovered from the tags.
