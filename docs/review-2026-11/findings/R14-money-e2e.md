# R14 — The money path end to end, as scenarios over time

Scope covered: `delivery/billing.py` (all), `core/store.py` (`payment_*`,
`pay`, `_hears`, `_release`, `remind`, `end_plan`, `plans_ending`,
`plans_ended`, `finish_setup`, `set_plan`, `group_bind`, `group_flags`,
`group_migrate`, `forget`, `footprint`), `core/users.py` (`PLANS`, `PRICES`,
`TERMS`, `extend`, `User`), `delivery/groups.py` (all), `account.offered`,
`group_offered`, `_group_screen`, the ban `Gate`, `telegram._send_row`,
`cmd_plan`, `cmd_user`, `cmd_ban`, `cmd_forget`, the money texts in
`texts.py` / `texts_en.py`; `docs/billing.md`, decisions.md "Plans and paying
for them", "Team", "/forget"; R01, I1-002 and the BACKLOG rows for billing.
Driven, not only read: a harness on the self-check's fakes with a
controllable clock (`time.time` replaced), a stateful fake Heleket behind
`aiohttp.ClientSession` (create and info, by uuid or order id, can be taken
down), `billing.check` passes walked minute by minute or day by day, the bot's
real handlers through `tests.helpers.Phone`, and the outbox flushed through
`telegram._send_row` so what a person actually receives is what is printed.

Not covered: `/stats` was not run (its rich send goes to the real Bot API in a
harness; read instead: it has no money in it); a real Heleket invoice; load.

Scenario scripts (scratch, not in the repo), run as
`cd /home/user/tg-parser && PYTHONPATH=. uv run python <scratch>/r14/sN.py`,
`<scratch>` = `/tmp/claude-0/-home-user-tg-parser/07046903-e027-55b9-ab42-9bbcb2d5205c/scratchpad`:
`h.py` (harness), `s1.py` trial → Plus → early renewal → reminders → Free;
`s2.py` same term twice, paying after `/stop`, a ban, `/forget`; `s4.py`
underpay, overpay, late payment within and after GIVE_UP, Heleket down an
hour, restart before the uuid is written; `s5.py` Team over three months
(bound, migrated, removed, renewed, back, reminded, ended, taken over, a third
member's link); `s6.py` Pro with three profiles ends, OPEN_MOST mix, month
ends and leap day, `/user`; `s7.py` an English payer's every notice in full;
`s8.py` a takeover's notice; `s9.py` name unknown at restart, Heleket down
with only expired invoices, `fail` / `system_fail`; `s10.py` a banned payer's short payment.

## Findings

### R14-001 [P2] A banned payer's invoice still settles: money taken, the plan put on an account that cannot use it, the payer never told, the admins told it as an ordinary sale
- **Where:** `src/tgparser/core/store.py:1358` (`pay`), `src/tgparser/delivery/telegram.py:1966-1971` (`_send_row` skips a banned reader's messages), `texts.payment_alert` (`texts.py:1764`), `store.forget` (`:1619`), `cmd_ban` (`telegram.py:3741`); `docs/billing.md` "The admins", decisions.md "/forget"
- **Category:** correctness
- **What:** `/ban` does nothing to the user's open invoices, and the invoice's pay button is a URL to Heleket's page that keeps working for its hour (and a payment confirmed late is settled for two days). `store.pay` checks only that a `users` row exists, so it extends the plan, queues «Оплата получена», and `_send_row` drops that message as "no longer takes it". The admins get the normal `💳 Оплата: … Теперь до … Pro`, nothing about the ban, and for a late one also «тариф выдан, пользователю написано», which is false. The same holds after `/forget` of a banned person: forget keeps their bare row (the decision), so a late payment "finds a payer" and is settled on the bare row as an ordinary sale — billing.md says it "finds no payer to extend, and reaches the admins by its number as money that bought nothing", which is true only for someone who was not banned. Every message the banned payer sends, `/paysupport` included, is answered «Доступ к боту закрыт». The same false "told" is in `_trouble`'s alert: a banned (or blocked) payer's `wrong_amount` builds the notice, `payment_close` queues it, the gate drops it, and the admins read «Пользователю написано…».
- **Scenario:** a user opens Pro 12 months ($200), is banned by mistake (or for a dispute) within the hour, and pays from the page still open in their browser: $200 at Heleket, `pro until 2028`, `banned=1`, no message to them, and an alert the admins read as a sale.
- **Evidence:** `s2.py`, S3b: `user 5104: pro until 2028-01-15 … banned=1 ['#5 prox12 $200 paid (paid)']`, nothing flushed to 5104, `admins: ['💳 Оплата: Анна @u5104 (5104) - Pro на 12 мес., $200, счёт #5. Теперь до 15.01.2028 11:56 Pro.']`, `/paysupport: ['Доступ к боту закрыт…']`. S3e (banned, then `/forget`, paid late): `['#8 prox1 $20 paid (paid)'] user 5107: pro … banned=1`, `admins: ['💳 Оплата: без имени (5107) - Pro … тариф выдан, пользователю написано.']`. `s10.py` (banned, `wrong_amount`): `payer received: []`, `admins: ['⚠️ Счёт #1 пользователя 5801: статус «wrong_amount» … Пользователю написано, что тариф не включился…']`.
- **Fix:** in `store.pay`, treat a banned payer like a gone one — refuse, and let `billing._trouble` close it `failed` and alert «оплатил забаненный пользователь — верни или разбань» (or settle and alert with the ban named); `_trouble` should then not queue a notice the gate will drop. Say "пользователю написано" only when the payer `takes_messages`. Optionally close a user's open invoices on `/ban` as `/forget` does. Fix billing.md's sentence. Effort: S.
- **Confidence:** reproduced

### R14-002 [P2] Admins cannot look up an invoice or see who has paid: `/user` shows no invoices, `/stats` and `/users` no money, while every notice tells the payer to quote the invoice number to support
- **Where:** `src/tgparser/delivery/telegram.py:3715` (`cmd_user`), `texts.user_html` (`texts.py:1567`), `texts.payment_trouble_notice` / `invoice_text` / `invoice_expired_notice`, `docs/billing.md` "Not done yet: Payments in /stats"
- **Category:** ops
- **What:** the invoice screen, «Счёт истёк», «Оплата … пришла, но тариф сам не включился» and `/paysupport` all ask the user to write to support with the invoice number, and the admins' alerts name the row id. Nothing in the bot finds an invoice by that number or lists a user's invoices: `/user` prints one line, `План: plus до 16.03.2027 11:02`, the same for a trial, a paid plan and one given by `/plan`; `/stats`, `/users` and the recap have no payer, payment or sum at all. Heleket's cabinet is searched by order id (`tgparser-<id>-<unix time>`) or uuid, neither of which the admin has from the number. The only way to answer "I paid, №17, nothing happened" or "how much came in this week" is sqlite on the VPS. R01-007 lists the missing records (amount, txid) and says no command lists payments; this is the support half of it, seen from the scenarios: the flow the texts set up dead-ends at the admin.
- **Scenario:** launch week: an `expired` invoice whose payer says they paid, a `wrong_amount` one, a `paid` after GIVE_UP — each needs its row's status, time, sum, uuid and the user, and the admin has `/user` with a plan line.
- **Evidence:** `s6.py`, S9: `/user 5401: План: <b>plus</b> до 16.03.2027 11:02` is the only money line for a user with four invoices (paid Pro, paid Plus …); grep of `telegram.py` finds no `store.payment` / `payments` reader; `/stats` builder has none (billing.md "Not done yet").
- **Fix:** a few lines in `/user`: the last invoices (`#id plan×months $usd status date`, `paid_until` source: trial / paid / given), and `/pay <id>` (or `/user #17`) showing the row with its order id and uuid; a line in `/stats` with payments and sums by day. Effort: S–M.
- **Confidence:** high

### R14-003 [P3] `fail` and `system_fail` close an invoice in silence: neither the payer nor the admins hear of it
- **Where:** `src/tgparser/delivery/billing.py:94` (`UNPAID`), `:444-445`, `_ran_out` (`:304`)
- **Category:** reliability
- **What:** only `cancel` is told to the payer, and none of the three to the admins. Heleket's `fail` is "payment error" and `system_fail` "a system error occurred": both can follow a transfer the customer made, and unlike `cancel` they are not "nothing came". The late re-read catches one that turns `paid`; one that stays `fail` leaves a payer who may have sent money with no word from the bot and nothing in front of the admins.
- **Evidence:** `s9.py`: `fail: ['#3 plusx1 $10 expired (fail)'] | payer heard: [] | admins: []`, `system_fail: … | payer heard: [] | admins: []`.
- **Fix:** alert the admins on `fail` / `system_fail` with the number (rare, so cheap), and tell the payer as for `cancel` with the support line. Effort: S.
- **Confidence:** reproduced (the silence); plausible that money moved on such a status — confirm with Heleket support.

### R14-004 [P3] The late re-reads are watched by nothing: Heleket unreadable while no invoice is open misses a late payment for good, and nobody is told
- **Where:** `src/tgparser/delivery/billing.py:391` (`_late`), `:451` (`_watch_reads` sees only the open invoices)
- **Category:** reliability
- **What:** a late read that fails is logged and retried after LATE_POLL; `_watch_reads` counts only open invoices. With no invoice open (the common case at night or at a small user count), Heleket down or the key revoked for the rest of an expired invoice's two days means a payment confirmed after expiry is never seen, and no alert says reads were failing.
- **Evidence:** `s9.py`: invoice ran out (`cancel`), turned `paid`, Heleket answering 503 until past GIVE_UP: `after: ['#2 plusx1 $10 expired (cancel)'] user 5702: free | admins told: []`.
- **Fix:** count failed late reads in `_watch_reads` (I1-002 suggested it), or alert once when the late reads have all failed for UNREAD. Effort: S.
- **Confidence:** reproduced

### R14-005 [P3] A Team bought for a chat whose feed already runs binds nothing there, and its paid term runs down from the payment with only «уже подключена» said in the group
- **Where:** `src/tgparser/delivery/groups.py:100-104` (`cmd_start`), `store.group_bind` (`store.py:1102`), `texts.GROUP_ALREADY`
- **Category:** ux
- **What:** a member who is not the owner cannot renew the group (`GROUP_PAY_OWNER`), so the way they have is «Team для группы» for a new one. Its link in the chat whose feed still runs is answered in the group «Лента в эту группу уже подключена», nothing in their DM, and their group's term — counted from the payment — runs out unused; the end and its reminder name «новая группа» with the add-the-bot button. Used in the same chat after the old feed ended, the same link takes the old group over instead (R02-007), keeping only the days left.
- **Evidence:** `s5.py`: `C binds in B's running chat: ['Лента в эту группу уже подключена…']`, `C's group: [(3, 0, 'team', '2027-04-16 …')]`, then `(5303, … '⏳ Team для группы новая группа закончится 16.04.2027…')` and `'Team для группы новая группа закончился…'` — $49 for a month nobody received.
- **Fix:** tell the link's payer in the DM that this chat has a feed, that the link works in another group, and to write to support for a refund; or start a group's term at its binding, not its payment (R01's question to the owner). Effort: S.
- **Confidence:** reproduced

### R14-006 [P3] A takeover tells the new payer the group's feed is set up as their first profile; it keeps the old owner's
- **Where:** `src/tgparser/core/store.py:1121-1138` (`group_bind`, held branch: the profile is copied only when the chat has none), `texts.group_bound_notice`, `texts.team_paid_notice`
- **Category:** correctness
- **What:** B's link used in a chat whose group's Team ended moves that group to B with its profiles (R02-007); the notice says «Ленту группы я настроил как твой первый профиль», and the feed B paid for matches A's niche.
- **Evidence:** `s8.py`: A's group reads `['order'] ['design']`; B (vacancies, video) is told «…настроил как твой первый профиль…»; afterwards `the group now B's: 1 reads: ['order'] ['design']`.
- **Fix:** in the held branch, say the group's feed was kept as it was (with the button to change it), or replace its profiles with the payer's first; and tell A (R02-007). Effort: S.
- **Confidence:** reproduced

### R14-007 [P3] A Team payment settled before the bot knows its own name loses its «➕ Добавить в группу» button for good
- **Where:** `src/tgparser/delivery/billing.py:192` (`message`), `telegram._ask_name` (`:2653`), `__main__.serve` (billing.loop starts with polling)
- **Category:** ux
- **What:** the notice body is drawn and stored in the outbox when `store.pay` settles. The first billing pass after a restart runs alongside `_ask_name`; a Team payment made while the bot was down (a deploy) can settle before `get_me` answers — at once if Telegram's API hiccups, since `_ask_name` retries every 30 s — and then «Теперь добавь меня в группу кнопкой «➕ Добавить в группу»» goes out without that button. The link is still on the group's screen behind «👥 Открыть группу».
- **Evidence:** `s9.py`: `'✅ <b>Оплата получена!</b> Team до 14.02.2027.\n\nТеперь добавь меня в группу кнопкой «➕ Добавить в группу»…' ['👥 Открыть группу [u:g1:go:menu]']`.
- **Fix:** draw the add button from the token at send time (as cards are drawn in `_send_row`), or hold the billing loop's first pass until the name is known. Effort: S.
- **Confidence:** reproduced (with the name unset); plausible in production (needs a Team payment pending at a restart and a slow `getMe`).

### R14-008 [P3] «Счёт №N истёк» for an invoice its payer never saw, after a restart between Heleket making it and the bot writing it down
- **Where:** `src/tgparser/delivery/billing.py:304` (`_ran_out`), `open_invoice` (`:237`)
- **Category:** copy
- **What:** the row is written first and the tap answered only after Heleket's answer is stored; a restart in between leaves a row read by its order id that Heleket knows, which runs out an hour later and is told to the payer by a number they never saw (unless they tapped again, which counts as moving on).
- **Evidence:** `s4.py`, S4e: `bot died: restart` → `ran out: ['#7 plusx1 $10 expired (cancel)']` → `heard: [('… 17:33 MSK', '⌛ Счёт №7 истёк - оплата по нему не пришла…')]`.
- **Fix:** do not tell `cancel` for a row whose invoice id was never written (`row["invoice"] is None`): its payer never had its page. Effort: S.
- **Confidence:** reproduced

### R14-009 [P3] "1 месяц" is 30 days and "12 месяцев" 365, said nowhere before paying
- **Where:** `users.TERMS` (`users.py:319`), `texts._term`, `texts.buy_button`, `texts.terms_screen`, `texts_en` the same
- **Category:** copy
- **What:** the terms are named in months and counted in days. Bought on 1 March, "1 месяц" ends 31 March; "12 месяцев" bought on 1 March 2027 ends 29 February 2028. Nothing before the payment says a month is 30 days; «Оплата получена» shows the date only after.
- **Evidence:** `s6.py`, S8: `Mar 1 2027 00:10 + 1 mo -> until 2027-03-31 00:10 MSK`, `+ 12 mo -> until 2028-02-29 00:10 MSK`, `Jan 31 23:30 + 1 mo -> 2027-03-02`.
- **Fix:** "1 месяц (30 дней)" on the term buttons or the terms screen, or the end date on the invoice. Effort: S.
- **Confidence:** reproduced
- **Decision:** `users.PRICES` comment: "A month is 30 days, a year 365." The rule is fine; the user is not told it.

## Checked and found sound

- **Trial → Plus → early renewal → end (`s1.py`)**, through the real `/tariff` taps: Plus bought on day 2 of the trial ends on day 35 (3 trial days carried), paid_over 3 months on day 20 ends on day 125 exactly; the reminder comes once, 24 h before (first pass past `end − REMIND`), the end once at the end, both in the reader's language (an English trial user's both in English), with the plans button; `reminded` is reset by a payment, so the new end is reminded again.
- **Same term twice (`s2.py`)**: a second tap within 55 minutes shows the same invoice; at 56 minutes a new one; both paid credit 60 days, each told once, each alerted once. No double credit from a status read twice, a second pass, or two passes reading one row.
- **Paying after `/stop`**: own plan lifts the stop, «Оплата получена» is delivered; a Team payment turns the stop into a pause and the notice with the add link is delivered.
- **Paying after `/forget`** (not banned): the open invoice is closed `expired/forgotten`, a payment confirmed within the hour is re-read 10 minutes on, refused (no payer), closed `failed`, alerted by number; a person who came back with `/start` before the late read is credited and told (the same Telegram id).
- **Underpay** (`wrong_amount_waiting` for the hour, then `wrong_amount`): nothing said while waiting (R01-003's remainder), then the payer told with the number and the fee explanation, the admins told that the payer was; English text checked. `locked` the same with "held or returned". **Overpay** (`paid_over`): credited as paid.
- **Late payment**: `cancel` read, «Счёт истёк» said, `paid` 50 minutes later settled on the late read with the plan from then, admins told it came late; at +47 h still settled; at +49 h not (R01-002's remainder, in the BACKLOG).
- **Heleket down for an hour mid-payment** (502 on every call): the admins told once after 10 minutes, the payment made during the outage settled on the first pass after it, the plan from then.
- **Restart before the uuid is written**: read by order id and settled as any other (the self-check covers `paid`); only the notice above is off.
- **Team over three months (`s5.py`)**: paid → link → bound (owner's first profile copied) → basic group made a supergroup (`group_migrate` moves the chat id) → bot removed (owner told, the days run as the notice says) → renewed while removed (+30 days on the running term) → back (told) → reminded once, ended once, the group told in its new chat id. A link used in a chat whose group's Team ended takes it over; the old owner's renewal paid afterwards is refused, closed `failed`, the old owner told with the number and support, the admins told — no double plan, no silent loss (R01-004 fixed).
- **Pro with three profiles ends**: back to one active, two kept frozen; Plus bought after keeps one active; `/tariff` on Plus offers Plus and Pro only; a cheaper stale invoice lengthens the dearer plan.
- **OPEN_MOST with a mix**: paid and expired invoices do not count; three open refuse a fourth (a Team renewal included); the same term as an open one is shown again whatever the number; one running out frees a place.
- **«Счёт истёк» not told** when another invoice was opened after it or one was paid since, nor to a stopped or blocked payer (the self-check's cases, and `s2`/`s4` passes).
- **A plan's end and a payment in the same pass**: the open invoices are read before the ends, so a renewal paid seconds before the end extends the running term; one paid seconds after starts from then — no day lost either way. `end_plan` and `remind` act only on the `paid_until` they were read with, so a payment between the read and the write is never undone.
- **Month ends, leap day, DST**: terms are added in seconds, so no month or DST arithmetic can go wrong; Moscow has no DST, and `_clock` names any other zone by its offset at that instant.
- **Languages**: every money notice an English payer receives is English (`s7.py`: expired, short, held, paid, Team paid, ending, ended, Team ending, Team ended); admins' alerts Russian; no long dash.

## Questions for the owner

- A banned payer (R14-001): refund, or keep the plan for an unban? Either way, should `/ban` close the user's open invoices?
- Should a Team term start when the bot is added to a chat rather than at payment (R14-005, R01's question)?

## Noticed outside my scope

- R01-010 still holds: the "Team ended" notice of a group never added carries the dead «➕ Добавить в группу» link (`s5.py`, `s7.py`). R01 / BACKLOG.
- R01-007 still holds for the admins' Team alert: «💳 Оплата: группа новая группа (0) - Team на 1 мес., $49» names neither the payer nor their id (`s7.py`). R01 / BACKLOG.
- A row whose order Heleket never received (a restart before `_create`) is read by order id every 30 s for two days, each failure a warning in the log: ~5 800 lines per such row. R08.
