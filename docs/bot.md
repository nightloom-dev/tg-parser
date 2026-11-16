# The bot: commands, health, «Отписал» and «Блок»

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
