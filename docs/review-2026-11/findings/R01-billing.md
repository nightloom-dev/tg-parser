# R01 — Billing and money

Scope covered: `src/tgparser/delivery/billing.py` (all); `core/users.py` plans,
`PLANS`, `PRICES`, `TERMS`, `allows`, `ends`, `extend`, `User.gets_cards`;
`core/store.py` `payments` / `groups` schema, `finish_setup`, `set_plan`,
`set_group_plan`, `payment_*`, `open_payments`, `pay`, `_release`, `_owe`,
`plans_ending`, `plans_ended`, `remind`, `end_plan`, `group`, `group_token`,
`group_bind`, `group_flags`; `delivery/groups.py` (all); `account.offered`,
`group_offers`, `group_offered`, `_team_buttons`, `_group_screen`, `answer_tap`,
`_show`, the ban Gate's wiring; `telegram.cmd_plan`, `_send_row` (what a plan's
end stops), the hook wiring and `__main__` loop; the billing texts in `texts.py`
/ `texts_en.py`; `tests/test_billing.py`, `tests/test_team.py` (read, not all
lines); `docs/billing.md`; decisions.md "Plans and paying for them" and "Team:
a feed into a group"; Heleket's public API docs (creating an invoice, payment
information, statuses, webhook, H2H guide, FAQ, ToS), Telegram's Bot Developer
Terms §6.2 and the Stars payments FAQ.

Not covered: the `/tariff` screens' rendering in `account.render` beyond the
offer logic; `delivery/outbox.py` internals; a run against the real Heleket API
(no keys, and `doc.heleket.com` is blocked for direct fetch here — read through
a search tool instead).

Repro scripts (scratch, not in the repo):
`/tmp/claude-0/-home-user-tg-parser/07046903-e027-55b9-ab42-9bbcb2d5205c/scratchpad/r01/`
`boot.py` (the test_pipeline bootstrap), `repro1.py`, `repro2.py`, `repro3.py`.
Run: `cd /home/user/tg-parser && PYTHONPATH=. uv run python <scratch>/r01/reproN.py`.

## Findings

### R01-001 [P0] Selling the plans for crypto through an external link breaks Telegram's bot terms, which Telegram is enforcing now
- **Where:** `src/tgparser/delivery/billing.py` (the whole provider), `texts.invoice_text`, `docs/billing.md` "Not done yet: Telegram Stars"
- **Category:** legal
- **What:** Plus, Pro and Team are digital services sold inside a Telegram bot, paid through a Heleket crypto invoice linked from an inline button. Telegram's Bot Platform Developer Terms §6.2 say "all transactions pertaining to digital goods and services must be executed exclusively through the exchange of Telegram Stars", and that a bot found using alternative payment systems may be made "inaccessible from store versions of Telegram or terminate[d] from Bot Platform"; the Stars FAQ answers "Can I accept payment in cryptocurrency instead of Telegram Stars?" with "No." §6.2.1 also requires every bot selling digital goods to answer `/paysupport`; the bot has no such command.
- **Scenario:** The bot opens `/tariff` to the public. Telegram's review (press of 2026-11-18, citing Kod.ru: Telegram mailed bot owners that bots taking non-Stars payment for digital goods, a subscription to the bot included, "may be blocked at any moment, no further notices", and that it is checking payments in all bots this week) flags it. The bot is hidden from the App Store / Play builds or removed, which takes the team's own feed with it; the owner's Telegram account is at risk too (§10).
- **Evidence:** `billing.py:118-125` builds a USD invoice at `api.heleket.com` and `invoice_screen` shows its `url` as a button; `grep -rn paysupport src/` finds nothing. Sources: telegram.org/tos/bot-developers §6.2, §6.2.1, §10; core.telegram.org/bots/payments-stars FAQ; pressaff.com/articles/telegram-digital-goods-in-bots-only-for-stars/ (2026-11-18).
- **Fix:** Before opening payments: sell through Stars (`sendInvoice` with `XTR`, `pre_checkout_query`, `successful_payment` settling through the same `store.pay`, `refundStarPayment`, `/paysupport`), keeping Heleket off the bot; or keep the bot free and the payments off Telegram entirely, after checking with a lawyer that this is enough (the FAQ says a website does not exempt sales "inside Telegram apps"). Effort: L.
- **Confidence:** high (the rule is quoted from Telegram's own terms; the enforcement wave is from secondary press)
- **Decision:** billing.md "Not done yet" chose the crypto gateway and says it "may draw a complaint; Stars would be the answer if it does". The terms say it is forbidden outright, and the penalty is removal, not a complaint.

### R01-002 [P1] An invoice closed on `cancel` is never read again: a payment Heleket confirms after the invoice expired gives no plan, no message and no alert
- **Where:** `src/tgparser/delivery/billing.py:309-310` (`_check_payment`), `store.open_payments`
- **Category:** correctness
- **What:** Within 30 s of an invoice's expiry, a `cancel` (or `fail`) status closes the row `expired`, quietly, and `open_payments` never reads it again. Heleket's FAQ says "If an invoice expires after a customer has paid it but before the network has confirmed it, the payment status will automatically change to 'paid' after several confirmations", and its docs say its staff may mark an invoice `paid` by hand ("something was wrong with the payment... we marked it as 'paid' manually"). Nothing in the bot would ever see either. There is no reconciliation against Heleket's payment history.
- **Scenario:** A freelancer opens a Plus invoice, goes to an exchange, and the withdrawal reaches the chain near or after the hour (exchanges hold withdrawals for minutes; BTC needs confirmations). The bot reads `cancel` at expiry and closes the row. Heleket later marks it `paid`. The user paid $10 and is still on Free; nobody is told; the owner finds out only from a complaint and Heleket's cabinet. Heleket's ToS §10.3-10.4 adds that an expired invoice's address may be reassigned, and late funds "may be credited to another active invoice" — someone else's.
- **Evidence:** `repro1.py` case 1 — status `cancel` then `paid`:
  `1. after cancel: expired cancel` /
  `1. after Heleket says paid: row expired | plan free | polled again: 0 | alerts: [] | said to user: []`
- **Fix:** Keep re-reading `expired` rows for a day or two after `at + LIFETIME` (settle on `paid`/`paid_over`, alert on money statuses); and add a daily pass over `POST /v1/payment/list` (payment history) that settles or alerts any `paid` invoice whose row is not `paid` — it also catches a restored database. Consider a longer `LIFETIME` (Heleket allows up to 12 h). Effort: M.
- **Confidence:** reproduced (the bot side); plausible that Heleket shows `cancel` before `paid` — confirm with Heleket support or a test invoice paid just after expiry.

### R01-003 [P1] An underpaid invoice — the common case when paying $10 from an exchange — is closed with nothing said to the user who paid
- **Where:** `src/tgparser/delivery/billing.py:55` (`ACCURACY = 1`), `:311-314`; `texts.invoice_text`
- **Category:** ux
- **What:** The invoice tolerates 1% short (10 cents on Plus). Exchanges commonly take the withdrawal fee out of the amount sent (about 1 USDT on TRC20), so a user who types the amount Heleket shows sends about 10% less. Heleket marks it `wrong_amount_waiting`, then `wrong_amount`; the bot closes the row `failed` and alerts the admins, and the user — whose money Heleket has credited to the merchant ("the actual payment amount will be credited to the balance") — is told nothing, ever. The invoice text does not warn that the fee comes on top.
- **Scenario:** Day one of the launch: several users pay $9 for a $10 plan, see no plan and no message, and write to support or call it a scam; each needs an admin to find the payment in Heleket and `/plan` them by hand (see R01-011 on how `/plan` can cut their remaining days).
- **Evidence:** `repro1.py` case 4: `4. wrong_amount: failed | alerts: 1 | said to user: []`. Heleket's FAQ ("underpaid invoice"): "This happens if the sender forgot to include the fee charged by the crypto exchange".
- **Fix:** Say on the invoice that the full sum must arrive, the exchange's fee on top; on `wrong_amount_waiting` tell the payer how much is missing and that the same page takes the rest while it is open; on `wrong_amount` tell the payer it arrived short and that the team will sort it out, with `/support`. Optionally credit days pro rata from `payment_amount_usd`. Effort: S (messages), M (pro-rata).
- **Confidence:** reproduced (silence to the user); high (fee pattern, per Heleket's own FAQ)
- **Decision:** decisions.md "Money that moved with no plan of it is the admins'... No automatic partial credit." The decision covers the crediting, not leaving the payer uninformed; at $10 a 1% tolerance does not do what billing.md says it does ("a wallet that sends the network fee short still bought the plan").

### R01-004 [P2] A paid invoice that `store.pay` refuses is polled every 30 s forever and never shown to anyone; reachable when another person's Team link takes over a group
- **Where:** `src/tgparser/delivery/billing.py:307-308`; `store.pay` (`core/store.py:1306-1318`); `store.group_bind` held branch (`:1092-1103`)
- **Category:** reliability
- **What:** `store.pay` returns None and leaves the row open when the payer row is gone or a group payment names a group its payer no longer owns; its comment says such a payment "stays open, and so in front of the admins", but `_check_payment` only reaches the alert branch for statuses outside `PAID`, so a `paid` row loops in `settle` silently. Ownership changes in `group_bind`: a link bought by B and used in the chat of A's ended group moves that group — profiles, numbers — to B. A's open renewal invoice for it, once paid, is stuck.
- **Scenario:** A studio's group G1 (owner A) ends; A opens a renewal invoice. Meanwhile colleague B buys "a new group" and uses its link in the same chat. A pays: $49 taken, G1 is B's, A's payment is `open` for ever, no alert, and G1 has vanished from A's «Мои группы».
- **Evidence:** `repro2.py`: `after B's link: group 1 owner 9202 | A's groups: [] | B's groups: [1]` / `A's paid renewal: open | polled 4 times | alerts: [] ` (four passes over ten days).
- **Fix:** In `_check_payment`, when the status is paid and `settle` returns None but the row is still open, close it `failed` and alert with the reason; in `group_bind`'s held branch, close or alert the old owner's open invoices for the held group (or refuse a link of another payer there). Effort: S.
- **Confidence:** reproduced

### R01-005 [P2] An invoice whose status cannot be read is never given up on nor alerted; a revoked key or a broken info endpoint goes unnoticed
- **Where:** `src/tgparser/delivery/billing.py:298-306`
- **Category:** ops
- **What:** On a read failure, a row with an invoice id returns early every pass (`if row["invoice"] or ...: return`), so it never reaches `GIVE_UP` and no alert is ever sent; each pass logs one warning per open invoice. `/status` shows nothing of billing (live or stub, open invoices, last good read). The pass is sequential with a 30 s timeout per call, so a hanging Heleket also delays plan ends and reminders by 30 s per open invoice.
- **Scenario:** The key is rotated in Heleket's cabinet, or `/payment/info` changes. Invoices keep being made (a tap alerts only if `/payment` fails too), users pay, and nothing settles; the owner learns of it from users.
- **Evidence:** `repro1.py` case 3, HTTP 401 on every read, passes at +0, +3 and +30 days: `3. unreadable after 30 days: open | alerts: []`. `tests/test_billing.py:113` asserts the `x` (HTTP 500) row stays `open`.
- **Fix:** Alert once when reads have failed for N minutes and once when they recover; after `GIVE_UP` close `failed` and alert like the other cases; a billing line in `/status`. Effort: S.
- **Confidence:** reproduced

### R01-006 [P2] A re-shown invoice says it is valid for an hour when it may have five minutes left
- **Where:** `src/tgparser/delivery/billing.py:195-197` (`open_invoice`), `texts.invoice_text` (`texts.py:618-624`, `texts_en.py` the same)
- **Category:** ux
- **What:** A second tap within 55 minutes shows the same invoice (`since = now - LIFETIME + 300`), and its text always says «счёт действует час» / "valid for an hour". `expired_at` from Heleket's answer is not stored.
- **Scenario:** A user taps Plus, leaves, comes back 50 minutes later and taps again; reads "an hour", starts an exchange withdrawal that lands after expiry — R01-002's loss, or Heleket credits it to another invoice.
- **Evidence:** the threshold above and the fixed text; `payment_waiting` (`store.py:1255-1263`).
- **Fix:** Store `expired_at` and show the real deadline («до 14:35 МСК»), or re-show only an invoice with most of its life left and open a new one otherwise. Effort: S.
- **Confidence:** high

### R01-007 [P2] No refund path, and too little recorded to reconcile against Heleket's ledger
- **Where:** `payments` schema (`core/store.py:149-162`), `billing.settle`, `texts.payment_alert`, `texts.payment_trouble`, `docs/billing.md`
- **Category:** ops
- **What:** On settle the row keeps only the status string; the amount actually received (`payment_amount_usd`, `merchant_amount`), coin, network and `txid` are thrown away, so an overpayment or a 1%-short payment is invisible. A refund made in Heleket's cabinet leaves the row `paid` and the plan running (a paid row is never read again), and no doc says what the owner does to refund. No command lists payments (billing.md "Not done yet"). The success alert for a new group says «группа новая группа (0)» and never names the payer; the trouble alert gives the row id but not the order id or uuid Heleket's cabinet is searched by.
- **Scenario:** A user asks for a refund, or the owner closes the month's books: every payment has to be matched by hand from the database and the cabinet.
- **Evidence:** `_status` returns only `payment_status` (`billing.py:137`); `texts.py:1576-1590`.
- **Fix:** Keep the result's amount, currency, network, txid on settle; a `refunded` status and a written procedure (refund in Heleket, `/plan` the user, mark the row); the payer's id and the order id in every alert. Effort: M.
- **Confidence:** high

### R01-008 [P3] A stale invoice paid after `/plan` gave a plan with no end turns "for ever" into a 30-day term
- **Where:** `src/tgparser/core/users.py:345-372` (`extend`)
- **Category:** correctness
- **What:** With a running plan that has no end (set by `/plan`), `extend` starts the paid term now and sets an end; a dearer plan bought over it ends in 30 days and falls back to Free, not to the forever plan.
- **Scenario:** A team member with an open Pro invoice is given Pro for ever with `/plan`, then pays the invoice: Pro for 30 days, then Free.
- **Evidence:** `repro3.py`: `5a. /plan pro forever, stale pro invoice paid: ('pro', ...) -> ends 30 days`, `5b. ... plus forever, stale pro invoice paid: pro 30 days, then free`, `5c. team forever (group), stale renewal paid: 30 days`.
- **Fix:** Keep a no-end plan's no end when the bought plan is not dearer, and alert the admins of a payment made by someone on a no-end plan; or close a user's open invoices on `/plan`. Effort: S.
- **Confidence:** reproduced
- **Decision:** `extend`'s docstring chose it ("A plan with no end (set by /plan) has nothing to carry: the paid term starts now"); the risk is only to the people `/plan` was used for.

### R01-009 [P3] Two quick taps on a term make two provider invoices
- **Where:** `src/tgparser/delivery/billing.py:195-213` (`open_invoice`)
- **Category:** ux
- **What:** `payment_waiting` only finds rows whose invoice id is written, which happens after the awaited `_create`; a second tap in that window opens a second row and a second Heleket invoice. Both are payable and each extends its own term, so nothing is lost, but a user can pay twice from two screens.
- **Evidence:** `repro3.py`: `7. two quick taps: 1 2 | invoices made at the provider: 2`.
- **Fix:** Treat an open row for the same plan, term and group from the last minute without an invoice as in flight (answer "a moment") or hold a per-user lock. Effort: S.
- **Confidence:** reproduced

### R01-010 [P3] The "Team ended" notice for a group never added still carries the dead «➕ Добавить в группу» link
- **Where:** `src/tgparser/delivery/billing.py:254-266` (`check`), `billing.message:152`
- **Category:** ux
- **What:** The notice is drawn before `end_plan` moves the group to Free, while `group_token` still returns the token, so it includes the add-the-bot link; once sent, that link binds nothing.
- **Evidence:** `repro3.py`: `ended notice: Team для группы новая группа закончился ... | link buttons: ['https://t.me/tgparser_bot?startgroup=...']` / `that link binds: None`.
- **Fix:** Leave out the add button in an ended notice (draw it as for a group on the default plan). Effort: S.
- **Confidence:** reproduced

### R01-011 [P3] `/plan <id> <plan> <days>` replaces the end, so an admin compensating a user can cut their paid days
- **Where:** `src/tgparser/delivery/telegram.py:3619-3626` (`cmd_plan`)
- **Category:** ux
- **What:** Days count from now and replace `paid_until`. The admins' alerts tell them to "выдай тариф через /plan" after an underpayment (R01-003); for a user with 20 paid days left, `/plan id plus 30` gives 30, not 50, and the reply does not say what was lost.
- **Fix:** An extend form (`/plan id plus +30`), or the old end in the reply with a warning when the new one is earlier. Effort: S.
- **Confidence:** high
- **Decision:** billing.md "The admins": "with days, it ends then" — documented, but it is the tool the alerts send admins to for money cases.

### R01-012 [P3] A term or plan dropped from `TERMS`/`PRICES` between invoice and payment makes the payment raise in every pass, unalerted
- **Where:** `src/tgparser/core/users.py:355` (`TERMS[months]`), `store.pay`
- **Category:** reliability
- **What:** `extend` looks the term up in today's `TERMS`; a deploy that removes a term leaves paid invoices of it raising `KeyError` inside `store.pay` (rolled back), logged by `check` each pass, never alerted, never credited.
- **Fix:** Store the term's days on the payment row when it is opened, and alert when settling raises. Effort: S.
- **Confidence:** high

### R01-013 [P3] One admin alert per tap while Heleket refuses invoices
- **Where:** `src/tgparser/delivery/billing.py:205-209`
- **Category:** ops
- **What:** Every failed `_create` alerts the admins; during an outage with many users tapping, that is an alert per tap.
- **Fix:** Alert the first failure and then once per N minutes with a count. Effort: S.
- **Confidence:** high

### R01-014 [P3] The status answer is not cross-checked against the invoice it is for
- **Where:** `src/tgparser/delivery/billing.py:132-137` (`_status`)
- **Category:** security
- **What:** Only `payment_status` is read; the answer's `uuid`/`order_id`, `currency` and `amount` are not compared with the row. It comes over TLS from Heleket's own API for the bot's own uuid, so it is not exploitable as written; it is cheap protection against a mis-keyed lookup (the order-id fallback after a database restore reusing an id).
- **Fix:** Settle only when the answer's `order_id` equals `_order_id(row)` and `amount`/`currency` match; otherwise alert. Effort: S.
- **Confidence:** high

## Checked and found sound
- **A payment is trusted only from Heleket's API.** `settle` is reached only from `_check_payment` (status read with the bot's own uuid, or its own order id, over HTTPS from `api.heleket.com`) or from `on_test_paid`, which needs an admin, the admin's own row, and a `stub-` invoice — a real uuid never starts with it. No user input reaches a status. `pay:buy` is checked against `account.offered`, `pay:grp` against `group_offers`/`group_offered` and the group's owner; a group id is length-checked. The ban Gate is an outer middleware on the dispatcher, so it covers billing's buttons.
- **Credited once.** `store.pay` marks the row `paid` with `WHERE status = 'open'` and extends the plan and queues the notice in the same transaction; a status read twice, two passes, or two processes extend nothing twice. A new group's payment writes the made group's id back, so a second read cannot make a second group. The loop runs passes one at a time.
- **Retries and restarts.** The order id `tgparser-<id>-<at>` is unique across a database started afresh; Heleket returns the existing invoice for a repeated order id (its docs), and a row whose uuid was never written is read by order id. A restart mid-settlement rolls back whole. Only the admins' alert after the commit can be lost.
- **Heleket's API as documented:** `POST /v1/payment` and `/v1/payment/info`, `merchant` and `sign` headers, `sign = md5(base64(body) + key)` over the bytes sent with slashes escaped, as the docs warn; `amount` a string, `currency` USD, `lifetime` 3600 in 300–43200, `accuracy_payment_percent` 1 in 0–5; success is `state: 0` with `result`; `payment_status` is the field (`status` duplicates it). `paid`/`paid_over` are final and credited; `cancel`/`fail`/`system_fail` final unpaid; `wrong_amount`, `locked`, `refund_paid`, `refund_fail` go to the admins; `check`, `process`, `confirm_check`, `wrong_amount_waiting`, `refund_process` (non-final per the H2H guide) stay open.
- **Amounts.** The invoice sum is `PRICES[(plan, months)]` stored on the row when it is opened; `extend` uses the row's plan and months, so a price changed later neither over- nor under-charges an open invoice. Overpayment is credited as paid (no refund of the excess, by design).
- **`extend` maths.** Same plan stacks; another plan converts at the ratio of monthly prices (5 trial days of Plus = 2.5 of Pro); a cheaper plan paid over a dearer one lengthens the dearer one; an end gone by carries nothing. Checked for arbitrage: Plus 12 months ($100) then Pro 1 month ($20) gives 212.5 days of Pro for $120 ($0.565/day) against Pro 12 months at $0.548/day — none.
- **Prices shown match what is charged.** `/tariff`, the terms screen, the term buttons, the invoice text and the Team screens in `texts.py` and `texts_en.py` all draw their sums from `users.PRICES`; vision.md, milestones.md and decisions.md give the same $10/25/100, $20/50/200, $49/129/490.
- **Plan ends and reminders.** `paid_until` is Unix seconds (no DST or time zone in the maths); an end is `paid_until <= at`, running is `until > at`. `end_plan` and `remind` only act if `paid_until` is unchanged, in the transaction that queues the message, once per end (`reminded`). A plan's end stops cards at send time too: `_send_row` skips a card for a reader whose `gets_cards` is now false (a group off Team). Free's held cards are released by `_release` on payment and on `/plan`.
- **Team.** A group's plan is extended apart from its owner's; only the owner can pay for it; the link token is 16 random bytes, used up on binding, refused while the group is off Team and good again after a renewal.
- **`/plan`.** Plan names validated against `users.plans()`, a group's plan only to a group and a person's only to a person, days 1–3650; a grant releases held cards.

## Questions for the owner
- Stars or crypto (R01-001): move the sale to Telegram Stars before launch, or take payments outside Telegram altogether? Either changes `billing.py` and the prices (Stars carry Apple/Google's cut and a payout through Fragment).
- A short payment (R01-003): credit days pro rata, or keep it manual and only tell the user? Raise `ACCURACY` to Heleket's maximum of 5%?
- Invoice lifetime: keep one hour, or allow several (Heleket allows up to 12) for users paying from exchanges?
- Refunds (R01-007): what is the policy — none, within N days, pro rata — and who does it?
- Should a link bought by one person be able to take over another person's ended group in the same chat (R01-004)? Today it moves the group, profiles and numbers to the new payer.
- A Team group's term runs from payment, not from when the bot is added: intended?

## Noticed outside my scope
- R02: `store.group_bind`'s held branch hands an ended group (its profiles, numbers and «Мои группы» entry) to whoever uses any paid link in its chat; the old owner is not told.
- R12: R01-001 is also a legal/terms issue — Telegram's §6.2.1 asks every bot selling digital goods to answer `/paysupport`.
- R08: restoring the database from a backup loses the record of invoices made since; nothing reconciles them with Heleket (R01-002's fix would).
