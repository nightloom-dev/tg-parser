# Plans, profiles and paying

What a user pays for, what each plan allows, how a payment becomes a plan, and
what happens when one ends. The code is `core/users.py` (the plans and their
prices), `core/store.py` (the `profiles` and `payments` tables, `pay`,
`end_plan`), `delivery/billing.py` (the providers — Telegram Stars and
Heleket — the loop, the buttons that buy), `delivery/account.py` (`/tariff`
and the profile screens),
`delivery/groups.py` (a Team group's chat) and `telegram._queue` (the
default plan's limits).

## The plans

| Plan | Profiles | Cards | Price |
|---|---|---|---|
| `free` | 1 | at most 3 a day, each 2 hours late, without Reddit | $0 |
| `plus` | up to 2 | every one but Reddit's, at once | $3.50 a week, $10 a month, $25 for 3, $100 for 12 |
| `pro` | up to 5 | every one, Reddit's too, at once | $7 a week, $20 a month, $50 for 3, $200 for 12 |
| `team` | up to 7 | every one, Reddit's too, at once, into a Telegram group | $17 a week, $49 a month, $129 for 3, $490 for 12, per group |

In Telegram Stars a price is its dollars times `STARS_PER_USD`, whole
(`users.stars`): at the default 50, Plus's month is 500 ⭐ and Team's year
24 500 ⭐. What a buyer pays Telegram for Stars and what Telegram pays a bot
out for them differ — the payout, through Fragment, was about $0.013 a Star
when this was written, after a hold of some weeks — so the rate is the
owner's to set between the two. 0 sells nothing in Stars.

Every plan has every filter. What a plan allows is `users.PLANS` — an
`Allows` of `profiles`, `filters`, `delay` (seconds), `daily` (cards a day,
`None` for no limit), `closed` (places whose posts the plan does not get) and
`group` (a group's plan, not a person's) — read
through `users.allows(plan)` and nowhere else;
a plan nobody knows is `free`'s. The prices are `users.PRICES`, keyed by
(plan, months), and a term's days `users.TERMS` (7, 30, 90, 365); 0 months is
the week, sold to try a plan for at what a week and a half of its month costs.
Heleket takes no invoice under $1 in USDT or USDC (`/payment/services`,
2026-12-24): Plus's week at half price is $1.75.
A new plan is a line in each and a name in `texts.PLAN_NAMES`; where more profiles are —
the hint past a plan's last profile, the note under the sections — is
`users.more_profiles`, in both languages; a few lines of `texts.py` still name
Plus and Pro by name (what an upgrade recounts) and are read again then. The self-check
holds every module but `users.py` to never comparing a plan's name;
`users.ends(plan)` says whether a plan runs out — all but the default one.

**Reddit is on Pro and Team** (`Allows.closed`; the owner, 2026-12-24): it is
the one source read through an API paid by the call
([reddit.md](reddit.md)). A post that came from Reddit alone reaches nobody on
Free or Plus, the trial included; one seen in another place too, a repost's
place included, reaches them from there. It is held back in the matching
(`match.PLAN`, after every filter of the user's), so it takes none of Free's
three cards. What a plan has none of is said where it matters: the greeting,
the plans' lines, the sources' screen — which has no button for such a place —
and `/me`, which counts the week's posts that would have fitted («За 7 дней ещё
N карточек под твои настройки было только на Reddit»). A user who goes from
Pro to Plus keeps their choice of sources; with nothing left of it but Reddit
it is not held to, so the feed does not end (`match.why_not`).

**The trial.** A user who presses «Готово» for the first time gets `plus` for
5 days (`users.TRIAL_PLAN`, `TRIAL_DAYS`, `store.finish_setup`): from that
press, not from `/start`, so a setup left half-done does not eat it. Only
`set_up` going from 0 to 1 starts it, and only on the default plan with no
end, so it never comes twice. Users who were set up before plans existed —
the team — get none: give them a plan with `/plan` (below).

It is called a trial where a user meets it, with how long it lasts and what
comes after: the greeting («🎁 Первые 5 дней - пробный Plus, бесплатно: …
Потом лента продолжит работать на Free: … Plus - $10 в месяц.»), the old
subscribers' invitation and `/help`; and «Готово» says «🎁 Пробный Plus до
<дата> - бесплатно. Платить ничего не нужно.» with the same after it, in
place of the plan line. «Готово» is drawn once and nothing can be paid
before it, so a plan with an end date there is the trial (or days `/plan`
gave, free all the same). Past «Готово» the plan line, the day-before
reminder and the end notice name Plus as any Plus: there is no trial flag
to tell them apart.

**Pro for everyone, until 2026-11-26 16:00 Moscow time** (13:00 UTC), for
the launch article (the owner, 2026-11-21; a day longer on 2026-11-24): until `users.PROMO_UNTIL` a
person whose own plan allows less than Pro has Pro's allowances
(`User.allows`, `User.promoted`) — five profiles, every card at once, no
limit a day. Nothing is written: the plan they hold, its end, its reminder,
what each plan is sold as in `/tariff` and a group's plan stay as they are,
and past the date nothing is left of it. A tap on «Тарифы» meanwhile says so
in a toast (`texts.PROMO`); a typed `/tariff`, which has no tap to answer,
sends the same line under the plans and deletes it `account.TOAST_SECONDS`
later. Wherever the plan is said (`texts.plan_line`: `/tariff`, `/settings`,
a payment's notice) a person on it reads «💳 Сейчас Pro до 26.11, 16:00 МСК,
потом тариф Plus до …», and «Готово» names Pro before the trial it starts
(`texts.PROMO_ENDS`, by hand as `PROMO` is). On 2026-11-24 the owner also put
every user but the team's on Pro until the same hour, by a one-off write to
the database (a copy of it from before kept beside it), so those go to Free at
that end, with the usual reminder a day before. The
self-check runs with it off (`test_pipeline.py`), and one check turns it on.

## Profiles

A profile is one section (orders or vacancies), one niche with its
sub-niches, and the filters: what used to be a user's whole settings. The
`profiles` table holds them, a JSON `Settings` each; `users.settings` is
no longer read: at every start `store._settings_to_profiles` makes a
non-empty one the first profile of a user who has none yet, and leaves the
column as it was, so a rollback to the version before still finds it (with
the settings of the day of the deploy). A profile kept from before has both
sections and every niche it had, all marked, and still works: a tap on a
marked one takes it off, as it did then, and one not chosen is picked alone
— the toast names the niches that went.

A user is matched on their first N profiles, oldest first, where N is what
their plan allows (`User.active_profiles`): a post reaches them when any of
those fits (`match.why_not_user`, which reports the reason of the profile
that came closest when none does). The rest are kept and shown, marked
«⏸ Профиль не действует» with the plan that would match them
(`User.frozen`), so a Pro user who drops to Plus loses nothing they set up.
What a card counts under in their own numbers is the union of the active
profiles' sections and niches (`User.wanted`).

**The screens.** With one profile `/settings` is the menu it always was, its
parts a tap away, plus «➕ Новый профиль» and «💳 Тариф». With several, the
menu lists them, a button each, and a profile opens its own screen — its
summary, its parts, «🗑 Удалить профиль» (with a confirmation; the last one
cannot be deleted). «➕» past what the plan allows opens the plans with a
line that says how many profiles Pro has. A new profile asks the section,
then the niche — one tap each — and lands on its sub-niches; one that would
repeat a profile the user has opens that one instead.

The callback data carries the profile: `u:e.17:bud:300` is profile 17's
budget, and `u:e:…` with no id is the first profile — every button drawn
before profiles existed still works. A button of a deleted profile is
answered «Этого профиля уже нет» and the menu.

## The default plan's limits

Applied when a card is queued (`telegram._queue`), not when it is sent:

* **the delay** — the card's outbox row gets `not_before = now + delay`, so
  the sender holds it; the speed of the feed in `/stats` leaves such cards
  out, since their lag is the plan's, not the feed's.
* **the daily cap** — `store.cards_on` counts the cards sent and owed on the
  day the new one would arrive (a card held past midnight counts against the
  day it arrives, once); a card past `daily` is not queued, counted
  `capped` in the user's numbers, and the first one of a day — the day it
  would have arrived — queues one line that says so («на сегодня они
  кончились… На Plus — всё и сразу»), after the delay like the cards before
  it. A card owed already is not counted twice.

A payment lifts both at once: `store.pay` moves the user's held cards to
now and drops the cap's line if it has not gone yet.

## Paying

`/tariff` (or «💳 Тариф» in the menu) is two steps. The first shows the plan
the user is on, what each plan gives and costs a month, and a button per plan
on offer (`account.offered`): every one but those cheaper a month than the
plan running, whose days would only become fewer days of it — and nothing to
a user whose plan has no end. A plan's button opens its own screen
(`plan.<plan>`): what it gives, how it is paid (`texts.pay_ways`: in Stars,
in crypto, or either) and a button per term with its sum — in Stars and in
dollars while Stars are sold, «1 месяц - 500 ⭐ ($10)» —
`pay:buy:<plan>:<months>`, checked against what is on offer when tapped. The
terms of a plan no longer on offer — a button drawn before a payment or
`/plan` — land back on the plans, and say so. Team's terms are on its own
screen the same way («👥 Team для группы»), and a group's on the group's plan.
A term is named in months and counted in days (`users.TERMS`), so each of
these screens says so before the tap (`texts.term_days`): «1 месяц» is 30
days and 12 months are 365, in both languages.

The tap opens an invoice in Telegram Stars while they are sold ([In Telegram
Stars](#in-telegram-stars), below), and in crypto otherwise — or from the
button «₿ Оплатить криптовалютой» under one in Stars, while Heleket is set
up, which is the same term's button with `:c` after it (`account.CRYPTO`).
A button drawn before there were Stars has nothing there, and opens one in
Stars. With neither, the stub ([below](#the-stub)).

An invoice in crypto (`billing.open_invoice`) is a `payments` row first,
then the provider is asked for an invoice whose order id is
`tgparser-<row id>-<row time>`, so neither a retry nor a database started
afresh asks for one twice; a second tap on the same plan and term within the
invoice's hour (up to five minutes before its end) shows the same invoice
again. A user holds three invoices in crypto they can still pay at most
(`billing.OPEN_MOST`, open and made within the hour, a group's included;
those in Stars cost no call and are not counted):
a tap on another term past them opens nothing and is answered «Уже открыто
несколько счетов…» in a window (`texts.INVOICES_OPEN`), since every open
invoice is a call to the provider every 30 seconds, one after another, and
one account tapping every term would hold a real payment's settling up
behind its own. The screen shows what it is for — its number (the row's id, what
`/support` and the admins' alerts find it by), the plan, the term and the
sum — until when it can be paid («до 14:35 МСК», the row's time plus the
hour, in `RECAP_TZ`: shown again, it may have minutes left, and the row is
written before the provider is asked, so it never reads later than the
provider's end), how to pay, in steps for someone who never paid in crypto —
the button opens the provider's page, a coin and a network are chosen there,
the exact sum it shows is sent from an exchange or a wallet with the
exchange's withdrawal fee on top (less buys nothing by itself), and the plan
turns on by itself minutes after the network confirms — that a card does not
work, and to write to `/support` with the number if something goes wrong; a
button to the provider's page, and one back to the plan's terms. No coin is
named: which are offered is the owner's setting in Heleket's cabinet. A provider that refuses closes the row `failed`, tells
the admins and answers the tap «Не получилось выставить счёт».

### In Telegram Stars

While `STARS_PER_USD` is above 0 a term's tap opens an invoice in Stars: a
`payments` row with its sum in `stars`, then a link to Telegram's own
payment window (`createInvoiceLink`, currency `XTR`, one price, no provider
token — the bot's token takes Stars) whose payload is the order id above,
named and described in the payer's language. A second tap within the hour
shows the same one, as in crypto. Its screen says the same as a crypto
one's — the number, the plan, the term, the sum in Stars, until when — and
how to pay: the button opens Telegram's window, which offers to buy the
Stars there when there are too few, and the plan turns on as soon as it is
paid; with Heleket set up, that the button under it pays in crypto; and to
write to `/support` with the number, since Telegram's own support does not
help with a bot's purchases (Telegram asks a bot to say so). A link Telegram
will not make closes the row `failed` and tells the admins
(`texts.stars_not_made`); the tap opens one in crypto instead when Heleket
is set up, and is answered «Не получилось выставить счёт» otherwise.

**Nothing is polled.** Telegram asks the bot before it takes the Stars
(`pre_checkout_query`, `billing.on_checkout`, to be answered within ten
seconds) and is told yes only for an invoice of this bot's in Stars, for its
sum, still open and within its hour, the asker's own, from someone not
banned — and for a group's plan, a group still theirs: everything
`store.pay` would refuse later is refused here, before anything is taken.
No is said in Telegram's window, in the payer's language (`texts.STARS_GONE`,
`STARS_NOT_YOURS`, `BANNED`). Yes is written down first: the row's `detail`
becomes `checkout` (`store.payment_checkout`), and such an invoice is never
closed unpaid until its payment is found or two days have gone by — not by
`/ban` nor `/forget` either, which leave it open for the payment to be found
and given back. Yes is said once: a second window on the same invoice is
told no, and the invoice is not shown again on a tap of its term, which
makes a new one — a second yes could let through a second payment that
nothing would look for if its message were lost. Then Telegram sends the
payment, a message with `successful_payment` (`billing.on_paid`, then
`take`):
Telegram's id of it is written into `charge` before anything else
(`store.payment_charge`), so a refund can always name it, and it is settled
as a crypto one is (`store.pay`: the plan, the held cards released, «Оплата
получена», the admins told with the sum in Stars). A message about Stars is
never held by the pace nor turned away by the gate (`account.money`):
dropped with what its payer wrote, it would be Stars lost. An invoice in
Stars nobody was told yes for is closed `expired` once its hour is out, and
told to nobody: nothing can be on its way.

**Stars that buy nothing go back by themselves** (`billing._give_back`,
`refundStarPayment`), with the admins told why (`texts.stars_refunded`): a
second payment of an invoice paid already — two windows opened at once —
whose payer is told it went back (`texts.stars_back_notice`); a payment of
an invoice the bot does not know or for another sum; and one `store.pay`
refuses because what the yes saw changed since — the payer banned or
erased, the group no longer theirs — closed `refunded`, its payer told in
the same transaction (not one banned or who blocked the bot). The same
payment found twice — its message, and the bot's list of Stars below — is
settled once and given back never: the two are taken one at a time
(`billing._taking`), and a payment whose invoice was closed since it was
written down was dealt with. When Telegram will not take Stars back,
the invoice is closed `failed`, its payer told that the payment came and
the plan did not (`texts.payment_trouble_notice`), and the admins told how
to return them (`texts.stars_not_refunded`): `/refund <номер>`, or for a
payment that is no invoice's own, Bot API's `refundStarPayment` with the
payer's id and the payment's id the alert names.

**A payment whose message was lost** — the bot confirms an update to
Telegram as soon as it has it, and a restart between that and `take`
writing it down loses it — is looked for in the bot's own list of Stars
(`getStarTransactions`, `billing._look_for_stars`): while an invoice told
yes is open, from the first pass after a start and every ten minutes
(`LATE_POLL`) after, a page of a hundred at a time from the list's start —
to its end, or, when the page runs newest first, to one that reaches back
past the oldest such invoice; fifty pages at most. A payment found there is
taken as its message would have been, for what the payer paid: the list
says what the bot got, so an affiliate program's share is added back
(`billing._paid_stars`). One still not found two days after its invoice was
made was never paid, and is closed `expired`, quietly — unless the list
could not be read meanwhile, or not whole (fifty pages that went on): then
whether it was is not known, and it is closed `failed` and told to the
admins (`texts.stars_unsettled`), who see the bot's Stars in @BotFather.
One whose Stars came — `charge` written down — and whose plan still was
not given two days on, each try to settle it failing, is closed `failed`
and told to the admins too (`texts.stars_stuck`): the plan with `/plan`, or
the Stars back with `/refund`.

Recurring Stars (a subscription, which Telegram renews every 30 days by
itself) are not used: a term is bought for itself, as in crypto, and
`users.extend` adds it up the same way.

### In crypto

**The provider** is Heleket, a crypto gateway, at `api.heleket.hk` (its
alternate host: `api.heleket.com` stopped resolving in November 2026):
`POST /v1/payment` makes an
invoice and `POST /v1/payment/info` reads it, each signed
`md5(base64(body) + key)` with the merchant id in a header; the body goes out
as PHP's `json_encode` writes it, every slash escaped, so the signature holds
whether Heleket checks the bytes or its own re-encoding. An invoice is in US
dollars, lives an hour, counts as paid up to 1% under its sum
(`accuracy_payment_percent`: a wallet that sends the network fee short still
bought the plan) and leads back to the bot from the provider's page
(`url_return`, `url_success`). `HELEKET_MERCHANT` and `HELEKET_KEY` are the
two settings. How its answers are read is from its public docs: the
self-check feeds the docs' own `/payment/info` answers — each status, an
invoice it does not know, its server error, and a page that is not JSON —
through the real call and `billing.check`, with only the HTTP session faked
(`tests/test_billing.py`), but none has been read from Heleket itself yet.
One real invoice of the smallest sum, paid end to end, is what would confirm
them.

**Settling.** The bot polls Telegram and has no public address, so there is
no webhook: every 30 seconds `billing.check` reads every open invoice back.
Paid (`paid`, `paid_over`) — `store.pay`, in one transaction, marks it paid,
extends the plan, releases the held cards and queues the message that says
so; only an open invoice is paid, so a status read twice extends nothing
twice. The admins are told of every payment, and whether its payer could be
told: not one who blocked the bot. Not paid (`fail`, `cancel`,
`system_fail`) — closed `expired`. A payment's error (`fail`, `system_fail`)
may follow money the payer sent, as nothing paid does not: its payer is told
in the transaction that closes it and in their language
(`texts.payment_failed_notice`, with a button to support) — its number, that
the payment did not go through, to write to `/support` with the number if
money left them, and that a new invoice is in `/tariff` — moved on or not,
but not one banned or who blocked the bot; and the admins are told its
number, whether the payer was, and that it settles by itself if Heleket
marks it paid later (below). One that ran out with
nothing paid (`cancel`) is told to its payer once, in the transaction that
closes it and in their language (`texts.invoice_expired_notice`): its number,
that a new invoice is in `/tariff`, and that a payment the network is still
confirming needs nothing — it is settled when it comes, below. Not told: an
invoice its payer moved on from — another opened after it, as a tap on
another term or on the same one with minutes left does, or one paid since
(`store.payment_moved_on`) — nor a payer who stopped the bot or blocked it
(logged; unlike a payment, it lifts no stop). Every invoice closed `expired`
is read again every ten minutes (`LATE_POLL`) until two days after it was
made — at the end of a pass, after the open invoices and the plans' ends,
and ten a pass at most (`LATE_MOST`), the longest unread first: `OPEN_MOST`
caps the invoices open at once, not the ones made, and one account tapping
terms leaves a hundred and more within two days, which read first held
every real payment behind them. Heleket's FAQ says an
invoice that expires while its payment waits for the network's
confirmations turns `paid` once they come, and its staff may mark one paid
by hand. Paid then, it is settled as any other — the plan, the payer told —
and the admins are told it came after the invoice expired; money that moved
on it and bought nothing goes to them as below. Money that moved with no plan
of it (`wrong_amount`, `refund_paid`, `refund_fail`, `locked`), a paid
invoice `store.pay` refuses (its payer is gone or banned, or the group it
renews is someone else's since — read again, it would be refused again), or an
invoice still open after two days — closed `failed`, and the admins told its
number: sorting it out is theirs, with `/plan`. When money moved, whoever
paid is told too, in the same transaction and in their language: that the
payment came and the plan did not — less than the sum, most likely an
exchange's fee taken out of it, held or returned by the provider, or a
refund of it that failed — that
the team knows, and to write to `/support` with the invoice's number
(`texts.payment_trouble_notice`, with a button to support); the admins'
alert says they were told. Not one who blocked the bot, who would never get
it, nor one banned (below). An invoice merely never settled is the admins'
alone: it may never have been paid. A status that cannot be read
is tried again on the next pass; when some read has failed in every pass
that read any for ten minutes (`UNREAD`) — a revoked key or a broken
endpoint, with which nothing settles — the admins are told once, with how
many failed and why, and told again only after a pass that read them all.
The late reads of the invoices closed `expired` count as the open ones' do,
and a pass with nothing to read neither starts that nor ends it: with no
invoice open, as at night, only the late reads ask, one every ten minutes,
and Heleket down until a payment confirmed late was past its two days would
otherwise have been missed with nobody told. An invoice
still unread two days after it was made is closed `failed` and told by its
number, as one never settled is: whether it was paid is for the admins to
see in Heleket's cabinet. A payment whose invoice id never got
written down — a restart between asking and writing — is read by its order
id, and closed only when the provider still does not know it two days on.
Its payer's tap was never answered with its page, so that it ran out or
failed is not told to them: they never saw it, and nobody could have paid
on it. Paid all the same, it is settled and told as any other.
One payment or user that fails is logged and left for the next pass; the
rest of the pass goes on.

Each of the admins' alerts here — a payment, a payment's error, money that
bought nothing, an invoice the provider would not make, reads that keep
failing — is said once:
the pass that settles or closes an invoice never reads it again. So one that
reached no admin (Telegram down, no admin who has opened the bot yet) is
kept and said again by a later pass, before anything newer, until one got
it (`billing._owed`, a `notify.Owed`, at its pace: a minute, then less and
less often). It is kept in memory: a restart forgets it, and the bot logged
it whole.

**A payer who had stopped the bot** (`/stop`, which holds every message)
still hears of the payment, in the transaction that queues it
(`store._hears`). Paid for their own plan, the stop is lifted, as «Готово»
and `/start` lift it: paying asks for the feed. A pause from before the stop
stays theirs to lift, and «Оплата получена» says so with «▶️ Включить ленту»
above its button. Paid for a group's plan, or money that bought nothing
(above), the stop becomes a pause instead: the notice — and a new group's
link — reaches them, and their own cards stay off as they asked.

**A banned payer.** `/ban` closes the person's open invoices `expired`
(`banned`, `store.payments_expire`) — all but one in Stars Telegram was told
yes to, whose payment is looked for and given back
([above](#in-telegram-stars)) — but the provider's page of one still
takes money for the rest of its hour, so it is read again for two days like
any expired one. A payment of someone banned that comes all the same — on
such an invoice, late, or on one opened before bans closed invoices — is
refused by `store.pay` and closed `failed`: the plan would be on an account
that cannot use the bot, and nothing said to them would reach them, since a
ban drops every message. The payer is told nothing; the admins are told
plainly (`texts.payment_banned`): return it in Heleket's cabinet, or lift
the ban with `/unban` and give the plan with `/plan`. A banned person erased
since with `/forget` keeps a bare row with the ban, and is refused the same
way.

**What a payment buys** (`users.extend`): the term is added to what is left
of the plan running — the same plan's days as they are, another's at the
ratio of their monthly prices (ten days of Plus are five of Pro), so an
upgrade mid-term loses nothing and the trial's days count as Plus's. The
default plan, an end gone by, and a plan with no end carry nothing. A
cheaper plan never replaces a dearer one still running — an invoice opened
before an upgrade and paid after it — its days are added to the dearer
plan's at the same ratio.

**Bought on the trial, a dearer plan waits** (`users.waits`; the owner,
2026-11-30). Pro paid while the trial runs does not start at once: the
trial's Plus runs its days, and Pro begins at its end for the whole term
paid (`users.next_plan`, `next_term`, in seconds). More Pro paid meanwhile
waits too; more Plus lengthens the trial's Plus as always and Pro starts
that much later. The trial is `store.plan_source`'s «trial», read before the
payment is marked paid. The payment's notice and the plans name both — «💳
Тариф Plus до 05.12.2026, потом Pro до 04.01.2027» (`texts.plan_line`,
admins' views through `_plan_term`) — with «⚡ Pro сейчас»
(`account.start_now_button`): Pro from that tap, the trial's days left
carried into it at the ratio of the prices, as an upgrade's
(`store.start_now`); tapped twice, or after Pro began, it says so and opens
the plans. When the trial's end comes, the loop starts the waiting plan
(`store.start_next`) instead of ending it, and says so; no reminder goes the
day before, since nothing ends. A Plus paid for (not the trial) and then Pro
is an upgrade, at once, as above. `/plan` leaves a waiting plan alone: one
whose plan /plan gave no end starts it only with the button.

**Cyber Week, until 2026-12-07 00:00 Kyiv time** (22:00 UTC the day
before; the owner, 2026-11-30): until `users.SALE_UNTIL` a term is sold at
`users.SALE` — Plus $2 a month, $5 for 3, $20 for 12; Pro $7, $17.5, $70;
Team $15, $37.5, $150 — through `users.price`, which the invoice, Stars and
every screen read; after it, `PRICES` again by itself. /tariff says it
above the plans («🔥 Кибернеделя: цены ниже до конца 6 декабря»), and it and
/help give the new monthly price with the old one beside it, «$2 (было $10)»
(`texts.cost`); a button has the new one alone. What a plan's days are worth against another's (`extend`) and
which plans are on offer stay `PRICES`'. An invoice keeps the sum it was
opened with, paid before or after the end. The self-check runs with it off
(`test_pipeline.py`), and one check turns it on.

**Promo codes** (the owner, 2026-12-24). A word that takes a percent off one
purchase of any plan and term, for so many people, until a moment set to the
minute: a row of `promo_codes`, made, changed and stopped with
[`/promo`](bot.md). A user sends the word to the bot as a
message, in any case (`account.unknown`); it is kept in `users.promo`, and
every screen with a price then shows the new one beside the old, with the code
and its end above. While a code runs that the user has not used, every screen
that sells has «🎁 Ввести промокод» (`account.ASK_CODE`): it opens Telegram's
own reply field, a bot having no other, and a word sent there that is no code
is said to be none and asked for again. What was asked is read from the message
replied to, so nothing is kept. It comes
off `users.price`, so off a sale's price too while there is one, in dollars and
in Stars alike; `extend` and what is on offer stay `PRICES`'.

- **A place is taken by a payment, or by an invoice still open, never by the
  typing** (`store.promo_codes`): a code cannot sell to more people than it is
  for, and an invoice nobody paid gives its place back. A refund does not.
- **Once each.** The payment clears `users.promo`, and the word sent again is
  answered that it is spent. Of two invoices opened with one code, Stars are
  refused for the second (`billing._payable`); crypto that comes for it anyway
  buys what it was opened for.
- **An invoice keeps its sum** when the code ends before it is paid. A tap on
  a screen drawn before the end opens none: the code is said to have ended and
  the screen is drawn again at the full prices (`store.promo_lapsed`).
- The invoice names the code (`payments.promo`): `/invoice` and the admins'
  message about a payment say it.

## Team: a group's plan

Team is for a Telegram group: up to seven profiles, every card at once and
with no limit, sent into the group instead of a DM, with «🙋 Беру» on each
card ([bot.md](bot.md#team-a-feed-into-a-group)). One person pays — the
group's owner — and the price is per group. There is no trial.

**A group is a reader of its own.** The `groups` table holds it: its
`chat_id` (empty until the bot is added), `owner`, `title`, `plan`,
`paid_until`, `reminded`, the `token` of the link that adds the bot, and
`present` / `can_post` — whether the bot is in the chat and may write there.
`store.group` and the rest read it as a `users.User` with `group` set to the
row's id, `owner` to the owner's, and `id` to the chat id, so matching
(`core/match.py`), the outbox and the screens take it as they take a person
and never ask which it is. Its profiles are rows of `profiles` under its chat
id (negative, as Telegram gives groups). Why a table of its own and not rows
of `users` is in [decisions.md](product/decisions.md#team-a-feed-into-a-group).

**Buying.** `/tariff` has «👥 Team для группы» under the person's own plans;
it shows what Team is, how it is connected and a button per term,
`pay:grp:0:team:<months>` — a new group. A group's own screen renews it with
`pay:grp:<group id>:team:<months>`, which only its owner can pay — an
invoice is opened and settled for its owner alone (`store.pay` checks it). The
invoice is the person's as any other: `payments.group_id` names the group,
NULL for a new one. When it is paid, `store.pay` extends the group's plan —
never the owner's own, which a Team payment neither reads nor changes — or,
for a new one, makes the group with a one-time token and writes its id back
to the payment, so a status read twice still makes one group. The owner is
told with a button to `t.me/<bot>?startgroup=<token>` — or, settled before
the bot knows its own name (the first pass after a restart), with the same
button to the group's menu, which draws the link when tapped; Telegram adds the bot
to the group they pick and sends `/start <token>` there, which binds the
chat (`store.group_bind`): the token is used up, the owner's first profile is
copied as the group's, and the owner is told. As many groups as are paid
for, each on its own term. A group whose Team ends before the bot is added
loses its link — it would bind a feed that sends nothing — and gets it back
with a renewal. A link used in the chat of a group whose Team ended renews
that group instead: the payment moves to it, the group just made is gone,
and the chat keeps one group, with its profile and numbers — the payer is
told its feed was kept as it was set up, whoever set it up, not made their
first profile. A link used in
the chat of a group still on Team binds nothing, and its term runs from the
payment all the same: its payer is told in the DM that the link still works
in another group, until when, and to write to support with the invoice's
number (`texts.team_link_held`) — whether a group's term should start at its
binding instead is the owner's question (R14-005). A group given
Team with no end (`/plan`) has nothing on offer, and an old price button
for it is refused.

**A group's end** is a person's: the same pass moves a group whose
`paid_until` has come back to the default plan — a group on it gets no
cards (`User.gets_cards`) — and tells the owner with a button to renew, and
the group that its feed stopped; a group whose Team ends within a day has its
owner reminded once. The person's own plan is apart, and ends on its own.

## A plan's end

The same pass moves every user whose `paid_until` has come back to the
default plan (`store.end_plan`) — or, with a plan bought on the trial
waiting, to that plan (`store.start_next`, above) — and queues the line that says so with the
button to the plans; a user whose plan ends within a day is reminded once
(`store.remind`, `users.reminded` holding the end it was for — a renewal
moves the end, and the new one is reminded of again). Both are in the
transaction that writes them, and an end moved meanwhile is left alone.

## The stub

With `STARS_PER_USD` 0 and `HELEKET_MERCHANT` or `HELEKET_KEY` unset there
is no provider: a user's
tap on a plan is answered «Оплата скоро появится», with whom to write to
meanwhile (the support team, as `/support` names it), and an admin's opens a test invoice (`stub-<id>`) whose «✅
Оплачено (тест)» settles it down the path a real payment takes — the plan
extended, the message queued, the admins told. Only the admin whose invoice
it is can press it. A test invoice nobody pressed is closed after two days.

## The admins

`/plan <id|@username> [plan] [days]` shows a user's plan and when it ends, or
sets it: with days, it ends then; without, never — the team's own plan. A
group's is `/plan <chat id> [plan] [days]` — the chat id is negative, and in
`/user` of its owner. A group's plan goes to a group and a person's to a
person; the default plan to either, which stops a group's feed. A group's plan
given to a person — `/plan @username team [days]` — is a new group of theirs
on it (`store.give_group`), made as a paid one is, with the token of the link
that adds the bot: the link goes to them in a DM (`texts.team_given_notice`)
and their own plan is left as it is. It is how the team gets a group's feed
without paying for it.
A person given a plan is told so in a DM, in their language: the plan, its end
and what it allows (`texts.given_notice`) — not when the plan is ended, and not
to someone who stopped the bot, blocked it or is banned.
Setting the default plan clears any end. A plan with no delay sends at once
what the one before it held back, as a payment does. A plan given with an
end is extended by a payment like any other; one given with no end has
nothing on offer in `/tariff`.

`/refund <номер>` gives back the Stars paid on an invoice — any with Stars
written down on it that are not back yet — and marks it `refunded`: what a
request to support, or Stars Telegram would not take back by themselves,
comes to. The plan they bought is left as it is — what it was before cannot
be told from what it is now — and `/plan` sets it if it should change. An invoice in
crypto is returned in Heleket's cabinet; `/invoice` shows an invoice in
Stars with its payload and Telegram's id of the payment, and the `/refund`
that returns it.

`/forget` ([bot.md](bot.md#personal-data-and-a-request-to-erase-it)), which
erases a person on their request, keeps their payments for the accounts —
plan, term, sum, invoice number, status and dates, under their id — and takes
out the link to the provider's page, which can show the payer's wallet. An
open invoice of theirs is closed `expired` — but one in Stars Telegram was
told yes to, left for its payment to be found and given back: one paid after
all is read again for two days like any expired one, finds no payer to extend — or, for a
banned person, whose bare row stays, a payer refused as banned
([above](#a-banned-payer)) — and reaches the admins by its number as money
that bought nothing. A Team group whose feed
runs stops the erasure until its plan is ended with `/plan <chat id> free`;
one that no longer runs, or was never added, goes with its owner.

## Not done yet

* **The AI features** — the plan's line is ready for them.
* **A group's forum topics.** A group with topics gets its cards in the
  general one; a topic of its own for the feed is for later.
* **Choosing which profiles stay active** when a plan allows fewer — the
  oldest are, for now.
* **Payments in `/stats`** — the admins get an alert for each, and the
  `payments` table has them all.
* **Crypto beside Stars.** Telegram's terms ask bots to sell digital goods
  and services for Stars alone; crypto stays a button under an invoice in
  Stars while Heleket is set up, and goes by unsetting its keys.
* **A real payment in Stars**, end to end, has not been made yet: the
  self-check feeds Telegram's updates through the real dispatcher with only
  the HTTP calls faked (`tests/test_billing.py`). Telegram documents no
  largest sum for an invoice in Stars; were Team's year (24 500 ⭐ at the
  default rate) refused, the admins would be told, and the tap opens it in
  crypto while Heleket is set up.
