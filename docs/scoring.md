# Order scoring and drafted replies

## Order scoring

Stages 1 and 2 decide whether a post is an IT order at all. Neither knows who
we are, so a real order for 1C, for Unity, for a landing at a tenth of our
rate, or one posted three days ago whose client has already found someone,
reaches the feed exactly like one we would take — and the only filter left was
reading every card to the end. Stage 3 is that reading, done once per order:
how well does it fit this team, and is it still worth answering.

The answer is the first line of the card:

```
🟢 5/5 · Бот с оплатой на aiogram — наше ядро, близко к кейсу из портфолио
📁 Бот записи с оплатой для сети салонов
```

`🟢` 5 and 4, `🟡` 3, `🟠` 2, `🔴` 1, and `⏳` when the order looks stale. The
second line names the closest portfolio cases, when there are any.

**Only a 4 or a 5 makes a card.** `SCORE_MIN` (4) is the lowest score
delivered. It was 5 for a day, and that kept out every order that names no
budget — most of the ones worth answering — so a 4 goes out too: ours, with
one thing a 5 needs missing (the budget, a clear scope, a post under a day old,
a language we read). An order under it is stored with its score, counted
`hidden` («скрыто фильтром») in `/stats`, journalled as `hidden` with why, and
sent to no chat — neither the topic nor the DMs — and no draft is written for
it. `/last` still draws it, with `🙈 Не доставлено: оценка 3/5, в ленту идут от
4/5` under its first line: the way to see what the minimum keeps out.
`SCORE_MIN=5` lets only a 5 through.

Its reposts fold into it like any other's, so an order hidden for what it is —
WordPress, the model's own 3 — stays one hidden order however often it is
posted. One hidden for what its copy lacked is no fold target (`again` in the
score, `store._foldable`): the client's fresh copy of a post that was read
three days late is read on its own, and with `SCORE_MIN=5` so is the reworded
one that adds the budget or the scope, and either may make a card. A verbatim
copy passes over only an original hidden for its age, since the same words
state the same budget. Only facts that put the order under the minimum count:
one hidden at 3 by the model's own number folds, whatever else it lacked.

A card with no score — a provider that timed out, an answer that did not check
out — reads `⚪ без оценки`, is marked `unjudged` and goes to private chats
only, never to the topic: the feed gets nothing the score did not pass, and
nothing is lost for it. With nobody subscribed in private it reaches nobody,
which it would not have before: it is counted `failed`, and the admins get a
DM about it once a day. `SCORE_MIN=1` delivers every card, the way it was
before there was a minimum.

It runs once per **new** order, after dedup — a repost is folded into its
original and keeps the original's score. While `SCORE_MIN` can keep the card
from everyone, the drafted reply waits for the score and is asked only for a
card that goes out; with `SCORE_MIN=1` the two run side by side and the card
waits for the slower. It costs one more request on `MODEL_SCORE` (the smart
model by default), capped by `SCORE_TIMEOUT` (30 s): a provider that hangs
loses the score, not the card. On a chain the models are raced for it, so a
free one that hangs cannot use it all up (see
[models and providers](llm.md#models-and-providers)).

What the model is given:

| Part | Where from |
|---|---|
| the scale and the rules | `llm.SCORE_PROMPT` |
| who we are, what we take and refuse, money and format | `profile/team.md` |
| what we have built, one case per `## ` heading | `profile/portfolio.md` |
| today, when the order was posted, what made stage 2 doubt it | the post, stage 2 |
| the parsed fields and the message itself | stage 2, the post |

The scale is anchored to conditions the model can check, because without
anchors nearly everything comes back a 4. A 5 is all of these at once:

* the direction and the stack are ones `team.md` takes — backend, API and
  integrations, webhooks, databases, bots, n8n and Make, parsing, deploy and
  servers — and nothing in it is on its «Не берём» list;
* the post states the scope of the work or lists its requirements;
* it names a budget or a rate, and the work comes to at least $100 at it;
* it was posted less than a day ago;
* it is in English, Russian, Ukrainian or Czech;
* nothing says it is closed.

A 1 is what the team never answers: anything on «Не берём» — frontend,
landings and design, PHP and WordPress, telephony (VoIP, Asterisk, SIP), pay in
equity, a revenue share or commission alone, «DM me» with no task, a free test
install or beta testers, a client in Russia or pay in rubles, a closed or
FILLED post — and a budget under $20 or a post over three days old. Reposts
and crossposts never reach the score: dedup folds them first, and a
crosspost that arrives as its title alone has no scope, so it is no 5.
The reasons and the facts are asked for before the number, for the same
reason. When `team.md` lists what the team takes in order
of priority, the rank breaks the tie for an order that sits between two levels,
and moves it no further. What the team takes or refuses lives in the
profile and not in the prompt: a change of positioning is a change to
`team.md`, the way the reply's wording lives in `REPLY_TEMPLATE`. The profile goes
first in the request and is the same string every time, so a provider that
caches prompt prefixes bills it once.

What comes back is checked wherever it can be, like stage 2's verbatim quote.
The facts a 5 rests on come back as fields of their own, and the code holds
the number to them (`llm._held`) rather than trust that the model held itself
to every line of the checklist:

| Field | Check |
|---|---|
| `score` | one of 1..5, or there is no score |
| `never` | what the team never takes that the order is: named, the score is 1 |
| `scope` | not `true`: 4 at most («нет объёма работ») |
| `budget_usd` | the job in dollars, a figure written as text read as a person reads it ("$5k", "€1.500"). None, or no budget in stage 2's own `budget` — a figure only stage 3 saw is a guess — 4 at most («бюджет не назван»); under $100, 4 at most; under $20, and stage 2 found one, 1 |
| `language` | an ISO code; not `en`, `ru`, `uk` or `cs`: 4 at most |
| — | rubles in stage 2's `budget`: 1. The post's age, from `Post.created_at`: over a day or unknown, 4 at most; over three days, 1 |
| `stale` | caps the score at 2, whatever number the model gave |
| `cases` | kept only when `portfolio.md` has a `## ` heading by exactly that name |
| `summary` | cut at 300 characters, escaped on the card |

The reasons the facts held it back are kept with the score as `held` — in the
journal, and on the card's ❌ line ahead of the model's own `gaps`. The
thresholds are `llm.BUDGET_MIN_USD`, `llm.BUDGET_FLOOR_USD`, `llm.FRESH_FOR`,
`llm.OLD_AFTER` and `llm.LANGUAGES`; the prompt is written from them, so the
model is told the numbers the code holds it to. A reason written where the
model was asked for null — «ничего», "N/A", «нет ограничений» — is no reason.
Keys stage 2's answer brings under the name of a later call (`score`, `check`,
`reply`, `hidden`, `unjudged`) are dropped there: they would stand for it.
`scripts/replay.py` scores each post as if it were read ten minutes after it
was posted (`llm.READ_AFTER`): its captures are days old by the time they are
replayed, and every order would be held back for its age.

**Vacancies are checked, not scored.** A staff vacancy (tier V) is no order
for the scale above, so `VACANCY_CHECK` (on) sends it to `MODEL_SCORE` with
`llm.VACANCY_PROMPT` and `team.md`, for three facts: `work` — `remote`,
`hybrid`, `office` or `unknown`; `closed` — what keeps a contractor in Ukraine
or Czechia out, a US-only role, W-2 or 1099, a citizenship or a clearance; and
`our_stack`. Its card goes to the vacancies' topic only when the work is
`remote`, nothing closes it and it is our stack; anything else — an office, a
hybrid, a vacancy that does not say it is remote — is `hidden` like an order
under the minimum, with the reasons as its note. A vacancy the check could not
be had for goes to private chats only, headed `💼 Вакансия · без проверки`.
`VACANCY_CHECK=0` sends them unchecked, as before.

The profile is two markdown files under `PROFILE_DIR` (`profile/` by default),
in the repo, so an edit is a reviewed commit that deploys itself. HTML comments
in them are notes for whoever edits them and never reach the model. Keep a case
to one to three lines — what was built, the stack, the domain, the size — and
no client names; past about 12 000 characters the startup log says so, because
every scored order pays for all of it.

Scoring is on out of the box, for both tiers: doubtful cards are the ones read
by hand, so the ones a score saves most time on. There is nothing to switch on;
`SCORE_TIERS` is only there to narrow it — `a` scores clean orders only, an
empty value turns it off, and with it the minimum: an unscored tier is
delivered as it always was — and anything else in it (`true`, `1`) stops the
start rather than quietly reading as "off". So do a `SCORE_MIN` outside 1..5
and a `VACANCY_CHECK` that reads as neither on nor off. A missing, empty or
unreadable `team.md` stops the start too, while either the score or the
vacancy check is on, and since the self-check validates the repo's own
profile, `deploy.sh` refuses such a commit before restarting anything. A
portfolio with no cases yet is only a warning: orders are then scored against
`team.md` alone. `/status` shows what is on, the chain, the minimum, whether
vacancies are checked and how many cases the portfolio has.

If the score itself breaks — the provider hangs, answers a bare number, the
profile cannot be read — the card goes out without it, to private chats only;
the vacancy check the same. The order is already stored by then, so a card
that is not sent is an order lost for good, and the score is never worth that.
A repost folded in while the card was waiting on the score or the draft is on
the card when it goes out.

Every order also keeps the message it was read from, whole, in `orders.text`.
The card links to it next to the client — `👤 @client · 📄 исходный текст` — as
a deep link into the bot, `/start text_<id>_<sig>`: the text arrives in the DM
of whoever tapped it, like the draft does, and that `/start` subscribes nobody.
The source link on the card goes to the chat, which is no help once the client
has deleted the post or to a reader who is not a member there. The text lives
as long as the order does; an order from before this was kept says so.

The link is signed — an HMAC of the order id keyed off `BOT_TOKEN` — because
order ids count up from one, and unsigned, every order still on disk would be
a loop away for anyone who can find the bot. Rotating the token retires the
links on old cards, which only live a week anyway. The bot learns its own
username for the link at startup and keeps retrying until Telegram answers, so
a `getMe` that failed once does not leave every card without it.

## Drafted replies

A new order also gets a first message to the client, written to one template,
`llm.REPLY_TEMPLATE`:

```
Hi <name>! I'm Artem from Nightloom Development, a team of four developers. <a detail from their post: where that usually breaks or how we would build it, 1–2 sentences>
<optional: one real project on the topic, in a sentence> <a figure if the post asks for a price; otherwise: The first piece is fixed-price, so you can judge the work before the rest.>
<one question answered in one line>

Artem · nightloom-dev.com
```

Text outside the angle brackets goes out word for word; `llm.REPLY_PROMPT` says
how each slot is filled from the order:

| Slot | Filled with |
|---|---|
| name | the client's first name from the post or its author; `Hi there!` when there is none |
| detail | one concrete thing from the post, in the client's words, and where that kind of thing breaks or how we would build it |
| real project | a `portfolio.md` case close to the order, in one sentence — or nothing, rather than a stretch |
| figure | a fixed-price ballpark in the post's currency, only when the post asks for a price or a rate |
| question | the one thing the post leaves open that most changes the estimate, never one it already answers |

The template is the operators' block: a change of wording, of who signs or of
the team's size is a change there, not in the prompt. The only project a draft
may mention is one in `profile/portfolio.md`, the file stage 3 cites cases from,
so a draft never claims work the team has not done; an empty portfolio leaves
the optional line out. The reply is written in the language of the post: an
English one gets the template as it stands, any other gets it translated, with
the company name and the signature left as they are. `REPLY_MAX_CHARS` (1200)
is a hard cap, well above what the template fills.

The figure is the model's estimate from the post alone — `team.md` names no
rate — so it is the first thing to check before sending a draft that has one.

The draft does not go on the card. A bound topic is read by the whole team and
only one of them writes to that client, so the card carries a **✍️ Черновик
ответа** button instead: tapping it sends the draft to that person's DM as a
code block, which Telegram gives a one-tap copy. Someone who has never run
`/start` is told so rather than silently getting nothing.

Drafting costs one more request on the expensive model, so it runs only for
orders that are new (a repost is folded in long before), only for the tiers
in `REPLY_TIERS` — tier A alone by default — and only for a card that goes
out: while the score can keep the card from everyone (`SCORE_MIN` over 1), the
draft waits for it. Set it to `a b` to draft for
doubtful cards too, or leave it empty to turn the feature off; anything else
(`true`, `yes`) stops the start rather than reading as off. The call is
capped by `REPLY_TIMEOUT`: delivery waits on the draft, so a provider that hangs
loses the draft, never the order.
