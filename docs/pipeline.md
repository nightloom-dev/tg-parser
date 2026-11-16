# The pipeline: the strict gate and dedup

The feed is for freelancers and for people after a staff job in three niches —
development, design and video, with the sub-niches of `core/niches.py` — and
has two sections, orders and vacancies. Copywriting, SMM, targeting, SEO and
marketing are not niches: posts about them are turned away for everyone.

## The two gates

Stage 1 reads bare messages in batches on the cheap model and is tuned for
recall: yes to anything that might be an order or a vacancy in one of the
three niches, no to self-promotion and CVs, ads, digests, chatter, bait and
every role outside them. Stage 2 sees one message with its context on the
expensive model, so it is where the criteria belong. Besides what the card
shows, it returns:

* `section` — `order`, work for a set result or term (a project, fixed price,
  hourly, a contract, ГПХ, B2B, outstaffing, even part-time and paid monthly),
  or `vacancy`, a hire onto the employer's own staff (an open-ended salaried
  position, full-time or part-time, office or remote). When unsure, it is an
  order, and an answer with a section the code does not know is read as one.

* `reject` — the first criterion the message fails, or null:

  | Reason | What it catches |
  |---|---|
  | `not_niche` | work in none of the three niches: SMM, ads, copywriting, SEO, marketing, mass-mailing, marketplace managers, support, sales — but building an automation *for* any of those (n8n, Make, Zapier) is development, and making their visuals or editing their videos is design or video |
  | `ad` | course, school or channel promos (a design or video course too), service offers, affiliate posts, and mass recruiting for AI-training, data-annotation or "remote tasks" platforms, whatever role it names |
  | `self_promo` | a freelancer, designer, video editor or studio advertising themselves or their portfolio, or a CV |
  | `digest` | several unrelated openings from different employers or clients in one post — not one order. One company hiring for several roles is not a digest |
  | `no_task` | money and urgency but no stated kind of work: the classic bait. A post that names the role or the work it hires for is not bait however short it is |
  | `closed` | the post itself says the work is taken or the hiring is over: «уже нашли», «неактуально», "position filled" |
  | `no_pay` | the work is not paid in money: for free, for a review, a portfolio piece or experience, a free test task or a contest in place of pay, equity, a revenue share or a commission alone. A paid order or vacancy that also asks for a test task is not this reason; stage 2 notes the test in `red_flags` |

  Every reason is dropped: no card, a `rej:<reason>` counter in `/stats` and a
  `rejected` row in the journal with stage 2's whole answer. Nobody wants any
  of these in either section, so there is no setting to keep some as a
  doubtful card any more (`DROP_REASONS` is gone). An answer in an older
  prompt's words is read in the new ones: `not_dev` is `not_niche`, and
  `vacancy` named as a reason, the way the prompt asked before vacancies were
  a section, is the vacancy section.

* `evidence` — a fragment copied verbatim out of the message that names the
  work to do: the thing to build, design or film, or the technology, tool or
  format to do it with («лендинг на Tilda», «логотип для кофейни»,
  «смонтировать ролики для Reels»).

`is_order: false` means nobody is offering work at all, and the post ends
there — unless the same answer names a reason. The prompt keeps `is_order`
true for anything that fails the criteria, so a reason is the model saying it
did see an offer of work, and the reason is what counts: a post answered
`false` and `digest` at once is counted as a digest. A section is no such
word, since every answer carries one — a job seeker's CV is about a job too —
and neither is a verbatim quote: a question names the technology it asks
about too.

Chatter, news, a question or a CV is nobody offering work. A business owner
asking whom to hire, or which agency or freelancer to pick, to build or fix
their own site, app or bot, or to make their design or video, is not that
kind of question. Stage 1 says yes to it as a client with a task, and stage 2
sets `is_order` true for it, so it is judged by the reasons like any other
offer of work. Stage 1 also lets through a request that bundles SEO or
marketing with building or rebuilding the site, for the build; stage 2 then
weighs it like any other.

An answer with no title, stack and description — a Hacker News post that
hires for several roles, or a LinkedIn contract that is only a role, a company
and a place, reads that way to some models — is still delivered: the card's
title is the post's first line with a word in it (cut at 100 characters), and
its description is the post itself (a LinkedIn contract's card adds the note
in [LinkedIn job alerts](mail.md#linkedin-job-alerts-by-mail)). Such a card
is folded only by the hash of its text, never by the fuzzy pass: three lines
of a listing are mostly its role, and two employers hiring for one role would
read to it as one repost. `/stats` counts these `empty`, so a prompt that quietly
stops filling the fields shows up there; they used to be dropped, and counted
as `rej:vacancy`, which read as the gate working.

## Tiers

An order reaches tier A only when `reject` is null **and** the quote is found
in the text the model was actually shown. That second half is the part a model
cannot fake: an ad for WhatsApp-blasting work names no work to cite, so it
lands in tier B however confidently it was written.

Tier B, doubtful, is stored and counted (`maybe`) and sent to nobody
(`pipeline.UNSENT_TIERS`): users judge a feed by its worst cards, and nothing
is lost by holding these back. An admin's `/last` draws them, marked
«🤔 Спорное — подписчикам не уходит» with why, and the journal's `card` says
`held: doubtful`, so a card held back on purpose is told from one that failed
to go.

A vacancy with no reason is tier V, quote or not, as it always was: its role
is the work, and a listing that is only a title has nothing else to quote.
Its card opens with «💼 Вакансия» and goes to the DM subscribers, like an
order. With nobody subscribed it is stored and counted and goes nowhere:
`/status` says so, and the admins get a DM about it once a day. Dedup keeps to
one side of that line: a vacancy repeats only a vacancy and an order only an
order (see [Reposts and duplicates](#reposts-and-duplicates)).

A vacancy whose post is only a title, a company and a place (`Post.title_only`:
a LinkedIn alert's listing, see [LinkedIn job alerts](mail.md#linkedin-job-alerts-by-mail))
is not delivered at all. Its card would say who hires and for what role and
nothing of the work: the letter has no description, and linkedin.com is not
read. From 5 to 10 October, LinkedIn's first days, that was 211 of the 217
cards its alerts made (46 to 63 on each full day), a digest's six at a time,
and the description stage 2 wrote for them was the title again or a guess.
`pipeline.stage_2_outcome` rejects it as `title_only`: counted in
`rej:title_only` («вакансия без описания: только должность и компания»),
journalled as `rejected` with stage 2's own answer beside it. Both stages are
still asked about it, since stage 2 is what tells a vacancy from a contract:
the drop saves the topic, not the model calls.

## What is read out of a post

Every post stage 2 lets through is read once, whoever is subscribed, into the
facts users are matched on; the matching itself is plain filtering on them,
with no model asked. Stage 2 is asked for them in the same answer as the
verdict, and `core/facts.py` checks each one: a value the code does not know
becomes nothing, never an error, since a fact that cannot be read must not
cost the post its card. They are stored in the order's payload:

| Key | Type | What it holds |
|---|---|---|
| `section` | `"order"` \| `"vacancy"` | see [The two gates](#the-two-gates); `facts.section` reads an order stored before sections from its tier |
| `niches` | `{niche: [sub-niche, …]}` | catalog keys only (`core/niches.py`); `[]` when the sub-niche cannot be told, `{}` when no niche can |
| `budget` | text or null | the pay as written: an order's budget, a vacancy's salary |
| `budget_usd` | whole dollars or null | that pay in US dollars, for a month of it when it is a rate |
| `budget_per` | `project`, `hour`, `day`, `week`, `month`, `year` or null | what the pay is per; `project` for a sum with no rate |
| `currency` | ISO 4217 code or null | the currency of the pay: rubles are `RUB` |
| `country` | ISO 3166 alpha-2 code or null | where the client or the job is, when the post says so |
| `work_format` | `remote`, `office`, `hybrid` or null | vacancies only |
| `location` | text or null | vacancies only, as written |
| `company` | text or null | vacancies only |

**Niches.** The model is shown the catalog's keys with what falls under each
and answers `{"design": ["brand"]}`; the code keeps only keys the catalog has
(`niches.clean`), so a niche or sub-niche it invents never reaches the stored
order. A sub-niche filed under the wrong niche moves to its own: sub-niche
keys are unique across the catalog for that reason. A post that spans two
niches — a design and its layout, a video and its motion graphics — carries
both. One that passes the gate with no niche the catalog has is still
delivered, and counted `no_niche` in `/stats`: a number that grows says the
prompt stopped naming them.

**The pay in dollars.** A model is no good at sums, so it only copies the pay
as written, and the code works out the dollars: the first figure, or the top
of the first range ("$750–1500" is 1500 — the filter asks whether the client
could pay what a user wants), times the rate of its currency in `facts.RATES`.
The rates are a fixed table of approximate ones, with no network: the budget
filter is a handful of thresholds, and a rate a tenth off moves an order
across one about as often as the client's own rounding does. The currency is
the budget's own mark first (`$`, `₽`, `грн`, `тенге`…) and the model's code
after; with neither — "40к" — there is no dollar figure, and the post counts
as naming no budget a filter can compare. **A rate is read as a month of it**
(`facts.PER_MONTH`): "300$/month" is $300, "$40/hour" $6 400 (160 hours),
"€80k per year" about $7 200. That is what such work pays for a month, and
the one number an order paid by the hour and one paid by the project can both
be held against the same minimum. So "$500" is 500, "50 000 ₽" 550, "€1.500"
1 620 (a dot before three digits groups thousands), "300$/month" 300 and no
budget nothing.

**Country and currency** are facts, not routes: no country or currency is
marked on a card or kept from anyone, and each user leaves out the ones they
want to. The country is only where the post says the client or the job is —
a city, a country, the labour law of the contract, the citizenship asked for —
never the currency, which is its own fact, and never the language: a foreign
company hiring remotely, posted in Russian, is not `RU`.

The card shows the niche under its title («🎨 Дизайн: Логотипы и фирменный
стиль»), the pay with what it comes to in dollars when it is in another
currency («💰 50 000 ₽ (≈ $550)», per the unit written), and for a vacancy its
company, format and place («🏛 Northwind Labs · 🏢 гибрид · 📍 Алматы»). A
vacancy that names no salary says nothing of it; an order says «💰 не указан».

## Reposts and duplicates

The same order shows up more than once: copied between chats, bumped the next
morning, or — the case that used to slip through — deleted and posted again a
few hours later. A reposted message carries a new id and a new link, so nothing
upstream recognises it, and `DEDUP_WINDOW` used to forget it after 30 minutes.
It is a day now, and the matching runs in three passes, cheapest first:

| Pass | Catches | Cost |
|---|---|---|
| `text_hash` of the message | a verbatim repost, incl. deleted-and-resent | one indexed lookup, **before** stage 2 |
| stemmed word overlap | throws out everything unrelated | a set intersection per candidate |
| `SequenceMatcher` on the parsed fields | a repost that was reworded | full ratio, only on what survived |

Which orders a new one may be folded into goes by tier
(`pipeline.FOLDS_INTO`): a clean order only into a clean order, a doubtful one
into a clean or a doubtful one, a vacancy only into a vacancy. A repost folded
into a card that reached fewer people reaches fewer people itself — a clean
order folded into a doubtful card, which went to nobody, would be lost — and
an employer hiring staff is not the same lead as a client with a task. The
hash pass, before stage 2 knows the tier, folds into clean orders only; a
repost of a vacancy or of a doubtful card costs one stage-2 read and is folded
by the passes after it.

The first pass is the one that pays for itself: an exact repost is folded into
its original without the expensive model ever seeing it again. It hashes word
characters only, so an added emoji, a swapped dash or re-flowed whitespace is
still the same message; an appended "UP, ещё актуально" is not, and falls
through to the fuzzy passes. Reddit closes every post in its feed with
"submitted by /u/… to r/… [link] [comments]", the one line that differs when
the same post goes up in several subreddits; the reader cuts it off
(`rss.unsigned`), so the copies hash as one and are folded before stage 2.
A crosspost made with Reddit's own button can arrive with no body, only its
title, and the hash does not match that to the original.

The middle pass exists because `SequenceMatcher`'s own cheap bound is useless
here — it compares character counts, and two unrelated Russian orders of similar
length score about 0.7 on that, right at the threshold. Comparing the first five
characters of each word (enough to survive Russian case endings) puts unrelated
orders under 0.3 and real reposts over 0.5, which is what makes scanning a day
of orders cost ~2 ms instead of ~150 ms.

The last pass takes `DEDUP_RATIO_CLIENT` (0.6) instead of `DEDUP_RATIO` (0.72)
when both orders name the same client: one person reposting their own task
rewrites more of it than a copy-paste between two chats does.

A repost never re-sends a card. It is appended to the original's link list and
the card already sent is edited in place — which matters most exactly when the
first message was deleted, since that link is now dead.
