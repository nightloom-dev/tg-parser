# The mailbox: forum job boards and LinkedIn alerts

## Forum job boards, by mail

The n8n and Make communities both post client work in one section — `Jobs` and
`Hire a Pro/Hire Help` — and both forbid reading the site with a script: their
rules say so and `robots.txt` closes the section feeds and the search. So
nothing here touches either site. Instead the account is subscribed to those
sections, the forum mails it on every new topic, and `sources/mail/` reads that
mailbox. n8n's `Questions` and `Help me Build my Workflow` are read the same
way, but only for a topic that offers to pay: the rest there is free advice.
Their Skool and Discord communities are not read at all: the rules there say no
as well. Subreddits are another matter — see [Reddit](reddit.md).

Switch it on by adding `mail` to `SOURCES` and filling the `MAIL_*` block in
`.env.example` (Gmail: IMAP enabled in settings, 2FA on, an **app password** —
the account password will not do). The connection checks the server's
certificate against the system's store before that password is sent:
`imaplib`'s own default checks none, so the adapter, `mailprobe.py` and
`dump_all.py` pass a verifying context. It is a source like the others: not listed in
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
| `List-ID` names a watched section | `jobs.community.n8n.io`, `hire-help.hire-a-pro.community.make.com`, `questions.community.n8n.io` or `help-me-build-my-workflow.community.n8n.io`, with `X-Discourse-Category` as the fallback when the forum's host is in `Message-Id` or `List-Archive` |
| `X-Discourse-Post-Id` present, no `In-Reply-To` | the first post of a topic; replies carry the reference, digests carry no post id |
| subject is not an advert | `[for hire]`, `[offer]`, `for hire`, `hire me` — contractors selling themselves, not clients buying |
| `X-Discourse-Sender` is not us | `MAIL_SELF`, default `nightloom` |
| the top `Authentication-Results` is Gmail's and has `dkim=pass` for a domain `MAIL_FORUM_DKIM` accepts for that forum, or one under it; for a domain that is not the forum's own, a single `Message-Id` on the forum's host as well (below) | every other header is the sender's to write, `List-ID` and the forum's own included: without it anyone who can mail the box puts a link of their choosing on every matching card, and pre-claims a real topic's id for good. Read as the LinkedIn check is (`sources/mail/auth.py`), before the body. A letter without it is `unsigned`: nothing claimed or queued, counted and journalled, a `WARNING` in the log, and an alert to the admins (below) |
| a question board's topic talks money | n8n `Questions` and `Help me Build my Workflow` only: an offer to pay, a budget or a sum, a hire, a freelancer (`PAID`). Most topics there are people after free advice; the rest are `unpaid`, counted and journalled |
| `X-Discourse-Topic-Id` is new | claimed in `mail_seen`, which `prune_seen` never touches. The key names the feed too (`mail:n8n:4120`): topic ids are per forum and the boards are in the same range, so a bare id would let one board silence the other |

Which domains vouch for a forum is a setting, `MAIL_FORUM_DKIM`: `<site>:<domain>`
pairs, comma-separated, a site named once per domain it may sign as. The
default is `n8n:n8n.io,make:make.com`, the forums' own domains, and unconfirmed:
both are hosted Discourse, which may sign as its host's mail domain instead.
`mailprobe.py 5 --all` shows a real letter's `Authentication-Results`. A value
that is not such pairs, names a site that is not watched, a domain without a
dot, or leaves a forum without a domain stops the start. Never a mail
provider's own domain (`gmail.com`, a bulk sender's): anyone with an account
there gets that signature too.

Nor, blindly, a hosting's. If hosted Discourse signs with one domain of its
own, every forum it hosts signs with it, and a real letter of the forum cannot
tell that from a domain of the forum's. So only a domain the forum's host is
under (`community.n8n.io`, `n8n.io`) is the forum's own and vouches alone; any
other vouches only for a letter with a single `Message-Id` on the forum's host
(`<…@community.n8n.io>`), which the hosting's software writes from the forum's
address and a neighbour's forum cannot. It used to vouch alone, and the alert
told the admins to add "the Discourse hosting's" domain: added, a site on the
same hosting at `community.n8n.io.evil.example`, whose `List-Id` names
`jobs.community.n8n.io` in passing, was the n8n board. With such a domain that
`Message-Id` and the link, taken only from the forum's host (`link_of`), are
all that tie a letter to the forum; before adding one, check in a real letter
of the forum that `From`, `List-Id` and `Message-Id` all name its host. That
holds only for a hosting that writes those headers itself and lets no
customer pick the forum's host. A mail service shared by its customers (the
`d=` of a SendGrid, Mailgun or SparkPost pool), or a Discourse anyone sets up
with the forum's hostname behind the same service, signs letters whose
`Message-Id` the sender writes too, so such a domain ties nothing to the forum:
losing that forum's topics is safer than adding it.

A wrong value turns every topic of that forum into `unsigned`, so `unsigned`
is decided only after every header check that turns a letter away for good
(`not_a_post`, `reply`, `self_promo`, `ours`): it is a topic lost to its
signature alone. Each one is tallied per forum (`n8n`, `make`, across its
sections) in `mail_state` under `unsigned:<site>`, by the `dkim=pass` domains
Gmail's own `Authentication-Results` shows on it, and the first of a day sends
the admins the tally since the last such alert: how many, signed by what or
not at all, the section of the last one, the `MAIL_FORUM_DKIM` entry and that
only the forum's own domain goes there, and, for a forum that signs only with
a hosting's, the checks above.
Once a day per forum, never per letter. The day is marked before the alert
goes, so a letter read again does not send it twice; an alert that reaches no
admin (Telegram down) is kept and sent again with a later cycle until one
gets it, less often the longer none can be reached (`notify.Owed`,
[bot.md](bot.md)). Kept in memory, as the other sources keep theirs: a
restart forgets it, and the bot has logged it whole. The alert names domains but never
offers one as the fix: a forger signs with a domain of their own just as
well, so a domain is added only after it is checked against a letter that is
the forum's beyond doubt. The tally keeps eight signatures apart and counts
the rest together, since what signs a letter is its sender's to choose.

The subject's shape (`n8n Community: <title>`, `📣 <title> — Make Community`,
or Discourse's bracketed `[n8n Community] [Jobs] <title>`) is used to lift the
title out, not to reject anything: the headers have already said what the letter is,
and a forum changing its subject format must not quietly cost us orders. A
subject that does not match is logged and read anyway.

What passes is a `Post` like any other: the title, a blank line, the whole post
with the forum's signature block cut off; the topic link from `List-Archive`
when it is on the forum's own site, and `<forum>/t/<topic id>` otherwise, since
it is the card's main button; the forum handle as the author; the letter's `Date` as when it was posted; and
an `about` line naming the board, the way an HN comment carries its thread's
title. It is shown to stage 2 as where the post was made and kept out of the
`evidence` check: every post from the board carries the same words
("n8n work"), and a quote of them would pass anything as tier A. From there it is the pipeline's: stage 1, the strict stage-2
gate, dedup against every other feed and the ordinary order card — or, for
tier B, one with no quote say, a card stored and sent to nobody. Both prompts name
workflow automation and integrations (n8n, Make, Zapier) as development
outright, or the whole board would read as `not_niche` and be dropped without a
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
`unsigned`, `reply`, `not_a_post`, `self_promo`, `ours`, `unpaid`, `no_topic` — next to stage 2's own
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
anyone looking at their app password. The alert is handed to the mailbox's
keeper (`notify.Owed`, as the unsigned topics' are), which tries one that
reached nobody again with the cycles, at its pace, until an admin got it,
the same text each time: the count of failures in it is the count when it
was made, so the bot logs it whole once and each try after in one line.
A new one after `MAIL_ALERT_EVERY` takes the place of one nobody got yet.
«✅ Почтовый ящик снова читается» after one that got there is kept the same
way; one still owed when the mailbox answers again is taken back, and a
mailbox nobody was told was down is not said to be back.

A letter is anyone's to write and a post its author's, so reading one costs
time in proportion to it and no more, and never the bot's. Every pattern that
cleans a letter is linear in it: the old ones were quadratic on a run of rules,
blank lines or spaces and on unclosed `<script` or `<`, and one letter of a
megabyte held the whole process for most of an hour, again after every
restart. Only the first 64 KB of a letter's text are read (`BODY_MAX`; the
stages read the first few thousand characters of a post), a `WARNING` says
when a letter was longer, and the letter is read in a thread, so a slow one
holds up the mailbox and nothing else. A LinkedIn letter's signature is checked
before its body is read, and a forum letter's before its body too, after
only the headers that can turn it away.

Memory is bounded the same way. Every letter in the folder is fetched, not
only the forums' and LinkedIn's, and a cycle holds its batch (`MAIL_BATCH`, 50)
before it reads the first, so fifty letters with 20 MB attachments were a
gigabyte, enough for the OOM killer and the same batch again after the
restart. Only the first megabyte of a letter is fetched (`LETTER_MAX`, a
partial `BODY.PEEK[]<0.n>`, which is still a peek): a forum letter or an alert
is tens of KB, and its headers and text come first, so a longer letter is cut
and still read. The size asked for beside it says when one was cut: counted
as `too_big` and shown in `/status`. Counted when the cursor moves past it,
which it does once: a batch read again after a failed cycle used to count
it again with every read.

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
created:`), since November 2026 a third, `Manage alerts: <url>`, whose link
logs its holder in to LinkedIn: it is dropped wherever it stands, or it would
be the first job's title and go to the models. Then a block per job — title,
company, location, up to two flag lines (`This company is actively hiring`,
`Apply with resume & profile`, which are dropped) and `View job: <url>` —
separated by rules of dashes. Everything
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
decide. A staff vacancy from it is a vacancy's card (see [Tiers](pipeline.md#tiers)):
for someone looking for a job the link is the point, and LinkedIn alerts are
most of the vacancies. It used to be dropped as `title_only`, when the feed
was for orders. A contract, freelance or fixed-term title makes an order's
card, since the title alone says there is paid work. What stage 2 wrote as
its description from three lines is the title again or a guess, so the
listing's own lines replace it. The card does not quote them — the title, the
company and the place are on it already — and says the rest is behind the
link, a vacancy's and an order's alike (`texts.TITLE_ONLY`):

> 📭 _Это только заголовок - описание по кнопке ниже_

in English "Only the title came through - open the post for the full
description". Its source line is «🟦 LinkedIn» and no more: the alert's title
is the owner's saved search, whose place can contradict the card's.

Stage 2 still reads the niche, the country and the company out of the title,
the company and the place, as it does for any post.

Such a card is folded only by the hash of its text, as a card made of the text
is: the role is folded across letters by `mail_seen` already.

| Check | Verdict when it fails |
|---|---|
| top `Authentication-Results` is Gmail's (`mx.google.com`) and has `dkim=pass` for `linkedin.com` or a subdomain — without it a forged `From` would become an order. The header is parsed, not searched: Gmail copies the envelope sender into it, so comments and quoted strings are set aside, a header that does not balance is not believed, and only the `dkim` results Gmail writes first are read. It is read as it came, never as Python's email package decodes it: Gmail echoes every signature's selector and identity, which the signer picks, a failing one's too, and decoded, an RFC 2047 encoded word or a no-break space in one became a `;` and a space that added a `dkim=pass` of the forger's naming. Gmail writes neither, nor any byte outside printable ASCII, so a header that holds one is not believed, and words are split only at spaces and tabs (`sources/mail/auth.py`) | `li_unsigned`: nothing queued, its alert id not believed |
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
to the [journal](operations.md#the-journal) with the subject and the jobs made out, a line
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
| `title_only` | always: the card says it is only a title and the rest — the task, or the vacancy's description — is behind the link |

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
per silence — kept and tried again with the cycles until an admin got it
(`notify.Owed`, the mailbox's other alerts' keeper).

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
[docs/linkedin-alerts-plan.md](linkedin-alerts-plan.md).
