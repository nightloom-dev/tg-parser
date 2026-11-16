# The pipeline: the strict gate and dedup

## The strict gate

Stage 2 sees one message with its context on the expensive model, so it is where
the criteria belong. It returns two extra fields:

* `reject` — the first criterion the message fails, or null:

  | Reason | What it catches |
  |---|---|
  | `not_dev` | SMM, ads, copywriting, SEO, mass-mailing, standalone/presentation design, marketplace managers, support — but building an automation *for* any of those (n8n, Make, Zapier) is development |
  | `ad` | course or channel promos, service offers, affiliate posts, and mass recruiting for AI-training, data-annotation or "remote tasks" platforms, whatever role it names |
  | `self_promo` | a freelancer or studio advertising themselves, or a CV |
  | `digest` | several unrelated openings from different employers or clients in one post — not one order. One company hiring for several roles is not a digest |
  | `no_task` | money and urgency but no stated kind of work: the classic bait. A post that names the IT role or the technology it hires for is not bait however short it is |
  | `vacancy` | a hire onto the client's own staff — an open-ended salaried position, full-time or part-time, office or remote — even for a developer. Work for a set term or result (a project, N months, hourly or fixed-price, a contract, ГПХ, B2B, outstaffing) is an order whatever else it says, and when unsure it is an order. Last on purpose: it is the one reason delivered, so a digest of openings, a recruiter's ad or bait dressed as a job takes its own reason first |

* `dev_evidence` — a fragment copied verbatim out of the message that names the
  thing to build or the stack to build it with.

`is_order: false` means nobody is offering work at all, and the post ends
there — unless the same answer names a reason. The prompt keeps `is_order`
true for anything that fails the criteria, so a reason is the model saying it
did see an offer of work, and the reason is what counts: a vacancy answered
`false` and `vacancy` at once still gets its card. A verbatim quote with no
reason does not count the same way — a question names the technology it asks
about too.

Chatter, news, a question or a CV is nobody offering work. A business owner
asking whom to hire, or which agency or freelancer to pick, to build or fix
their own site, app or bot is not that kind of question. Stage 1 says yes to it
as a client with a task, and stage 2 sets `is_order` true for an owner asking
how or whom to hire to build their own product, so it is judged by the reasons
like any other offer of work. Stage 1 also lets through a request that bundles
SEO or marketing with building or rebuilding the site, for the build; stage 2
then weighs it like any other.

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

A card reaches tier A only when `reject` is null **and** the quote is found in
the text the model was actually shown. That second half is the part a model
cannot fake: an ad for WhatsApp-blasting work has no buildable deliverable to
cite, so it lands in tier B however confidently it was written.

Tier B, doubtful, is stored and counted (`maybe`) and sent to nobody
(`pipeline.UNSENT_TIERS`): users judge a feed by its worst cards, and nothing
is lost by holding these back. An admin's `/last` draws them, marked
«🤔 Спорное — подписчикам не уходит» with why, and the journal's `card` says
`held: doubtful`, so a card held back on purpose is told from one that failed
to go.

Reasons in `DROP_REASONS` (default: all but `vacancy`) end delivery there —
the counter still moves, no card is sent. Set the variable to nothing to
keep every reject as tier B, stored and sent to nobody, and deliver `vacancy`
as tier V (but for a vacancy that
is only a title, below). What is left in tier B by default is a card with
no reject and no verbatim quote.

`vacancy` is tier V instead: a staff role in IT — full-time, part-time, office
or remote — is not work the team takes as it stands, but an employer looking
for one is a client to offer a contractor. Its card opens with
«💼 Вакансия» and goes to the DM subscribers, like an order. With nobody
subscribed it is stored and counted and goes nowhere: `/status` says so, and
the admins get a DM about it once a day. Putting `vacancy` back in `DROP_REASONS` turns
what stage 1's prompt says of vacancies back to what it was — always no — so
stage 2 is not billed for them either. Dedup keeps to one side
of that line: a vacancy repeats only a vacancy and an order only an order (see
[Reposts and duplicates](#reposts-and-duplicates)).

A vacancy whose post is only a title, a company and a place (`Post.title_only`:
a LinkedIn alert's listing, see [LinkedIn job alerts](mail.md#linkedin-job-alerts-by-mail))
is not delivered at all. Its card would say who hires and for what role and
nothing of the work: the letter has no description, and linkedin.com is not
read. From 5 to 10 October, LinkedIn's first days, that was 211 of the 217
cards its alerts made (46 to 63 on each full day), a digest's six at a time,
and the description stage 2 wrote for them was the title again or a guess.
`pipeline.stage_2_outcome` rejects it as `title_only`: counted in
`rej:title_only` («вакансия без описания: только должность и компания»),
journalled as `rejected` with stage 2's own answer beside it. (With `vacancy`
in `DROP_REASONS` it is dropped as `vacancy`, like any other.) Both stages are
still asked about it, since stage 2 is what tells a vacancy from a contract:
the drop saves the topic, not the model calls.

A vacancy hired in Russia or Belarus is marked on its card —
«💼 Вакансия · РФ», «· Беларусь», or «· в рублях» — and goes to the DM
subscribers like any other; it used to be kept out of a group feed of
vacancies, and the mark is what is left of that. Stage 2 names the country of
the job market in `country` (the office, the labour law, the currency, the
citizenship asked for — never the language of the post); a salary in rubles in
`budget` decides only when it names no country. The countries are
`llm.PRIVATE_MARKETS`. Kazakhstan and orders from any country are not touched.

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
