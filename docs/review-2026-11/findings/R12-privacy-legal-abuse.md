# R12 — Privacy, legal/compliance and abuse

> **Not legal advice.** The reviewer is not a lawyer. Every legal point below
> is a risk, with the page it comes from, and a question for the owner. None of
> it is a verdict. Which law applies depends on facts the repo does not hold:
> the seller's residency and legal form, and where the server stands. A lawyer
> in the seller's jurisdiction should confirm each point before launch.
> Pages were read on 2026-11-20.

Scope covered: `core/users.py`; the schema of `core/store.py` and its user,
profile, group, takes, payment, user_days, journal, blocked and prune functions;
`delivery/account.py` (`/stop`, `/me`, `own_numbers`, `support`, `Gate`,
`may_edit`, `on_tap`); `delivery/groups.py`; the owner's commands in
`delivery/telegram.py` (`/users`, `/user`, `/ban`, `/plan`, `/broadcast`,
`/logs`, `/last`, `/mail`); card rendering (`render`, `cb_take`, `_queue`,
`_sample`); `delivery/billing.py`, from the abuse angle only; `core/logs.py`;
`sources/telegram/adapter.py`, for what it stores about authors;
`scripts/dump_all.py`; `docs/bot.md`, `docs/billing.md`, `docs/product/*`.
Web: Telegram's Bot Developer ToS, its Standard Bot Privacy Policy, the API ToS,
the Content Licensing ToS, 282-ФЗ, and Heleket's AML policy.

Not covered:
- Reddit's, HN's and the job boards' own terms on redistributing posts, which
  belong to R07.
- The LLM providers' data-processing terms, beyond the fact that post text
  reaches them.
- Tax rules.
- Whether Apple and Google class this subscription as "digital goods". That
  is very likely, but I did not check their guidelines directly.

Repro scripts are in
`/tmp/claude-0/-home-user-tg-parser/07046903-e027-55b9-ab42-9bbcb2d5205c/scratchpad/r12/`:
`repro.py` (direct handler calls) and `repro2.py` (through the real dispatcher,
with `tests.helpers.Phone`). Both run with the test environment: an in-memory
database and a fake token. Nothing was sent anywhere.

## Findings

### R12-001 [P0] The only way to pay, crypto through Heleket, may be unlawful for the seller and outside the gateway's served countries
- **Where:** `src/tgparser/delivery/billing.py:188` (`open_invoice`), the whole of `billing.py`, and `docs/billing.md`.
- **Category:** legal
- **What:** Every plan is sold only for crypto, through Heleket. The audience is "Russian-speaking, from the CIS" (`docs/product/vision.md`). Two independent rules collide with that:
  1. **282-ФЗ «О цифровых валютах и цифровых правах»** (04.08.2026, in force since 01.09.2026), ч. 6: «В Российской Федерации запрещается принимать … цифровые валюты … в качестве средства платежа, или встречного предоставления … за … оказываемые услуги».
     - Its predecessor, 259-ФЗ ст. 14 ч. 5, already barred Russian legal entities and residents (183+ days a year in Russia) from accepting crypto as payment. The same law's ч. 7 barred spreading information about offering crypto as payment.
     - ч. 7 of the new law exempts foreign-trade contracts between residents and non-residents.
  2. **Heleket's AML policy** (last updated June 23, 2026), §6.1 "List of Non-Serviced Jurisdictions", includes Russia (RU), Belarus (BY), Ukraine (UA) and the United States (US).
     - §5 does not onboard or serve a client "located, resides, is registered, operates, or has a substantial connection with a non-serviced jurisdiction".
     - §7.2–7.3 screen IP addresses and geolocation, and reserve the right to "freeze assets" and "suspend the Account".
- **Scenario:**
  - A seller who is a Russian resident or company takes USDT from a subscriber in Russia. This is exactly the case ч. 6 bans, and the foreign-trade exemption does not cover a resident payer.
  - Separately, a merchant account run from Russia, or invoices paid from RU/BY/UA IP addresses, falls in Heleket's prohibited categories. Heleket can freeze the balance that holds every subscription paid so far.
  - Either way, the payment path the launch relies on can be shut, and the money in it frozen.
- **Evidence:**
  - Pages: http://www.kremlin.ru/acts/bank/53543 (the law's text, ч. 6 and ч. 7), https://www.consultant.ru/legalnews/32251/ («С 1 сентября 2026 года нельзя принимать цифровые валюты … как средство платежа»), https://advolaw.ru/zakon-o-cifrovyh-valyutah-282-fz-283-fz-2026, and https://heleket.com/aml-policy (§5, §6.1, §7.2–7.3).
  - Repo: `docs/billing.md` names Heleket as the provider, and the invoice text reads «Оплата криптовалютой по кнопке ниже».
- **Fix:** This is not a code change. Decide first:
  - who the seller is (country, legal form);
  - whether Russia, Belarus and Ukraine are markets.
  
  Then choose a payment path that fits both. Telegram Stars (R12-002) settles the Telegram side and moves the payer's side to Apple, Google or Fragment. Get a lawyer's view on Stars income for a Russian resident too.

  Until the decision is made, do not open sales to the public. Effort: M to L, depending on the path.
- **Confidence:** plausible.
  - The text of the law and of Heleket's list is certain (high).
  - Whether they apply depends on the seller's residency and Heleket's merchant agreement, neither of which is in the repo.
  - What would confirm it: the owner's residency, plus a written answer from Heleket support on whether it serves a merchant run from, or payers in, RU/BY/UA.

### R12-002 [P1] Selling the subscription outside Telegram Stars breaks the Bot Developer Terms §6.2
- **Where:** `src/tgparser/delivery/billing.py` (the whole flow), `docs/billing.md:237`.
- **Category:** legal
- **What:** A Plus, Pro or Team subscription is a digital service sold inside the bot. §6.2 of the Bot Developer ToS says such transactions "cannot be processed through third-party payment providers … must be executed exclusively through the exchange of Telegram Stars". There is also no `/paysupport`, which §6.2.1 expects for disputes.
- **Scenario:**
  - A complaint, a competitor's report, or a routine review flags the external crypto link.
  - Per §6.2, the owner's account gets a notice. "Should you fail to comply with such notices, we may have to make your TPA inaccessible from store versions of Telegram or terminate it from Bot Platform."
  - The bot is the whole product.
- **Evidence:**
  - https://telegram.org/tos/bot-developers §6.2 and §6.2.1 (a copy of the page is in the scratch dir, `botdev.md`).
  - `docs/billing.md`, "Not done yet": «Telegram's terms ask bots to sell digital goods and services for Stars. A crypto gateway for a subscription may draw a complaint; Stars would be the answer if it does.»
- **Fix:** Sell through Stars (`sendInvoice` with currency `XTR`; `refundStarPayment` exists for refunds). Keep crypto at most as an option outside Telegram, such as a web page, after a lawyer's view. Add `/paysupport`. Effort: M.
- **Confidence:** high for the rule. Enforcement is plausible: it comes after a notice, so it is not immediate.
- **Decision:** `docs/billing.md` knowingly accepts the risk ("Stars would be the answer if it does"). It is still a launch risk, because the remedy Telegram names is removing the bot. Together with R12-001, Stars may be the simpler path anyway.

### R12-003 [P1] Money is taken with no terms or public offer, no privacy policy, no refund terms and no seller identity
- **Where:**
  - `src/tgparser/delivery/texts.py` and `texts_en.py`: no such text exists. A grep for оферт, политик, конфиденц, возврат, privacy and refund finds nothing user-facing.
  - `delivery/billing.py`: no refund path, and no payer address or txid stored in `payments`.
  - No `/terms`, `/privacy` or `/paysupport` command.
- **Category:** legal
- **What:** The bot sells 1-, 3- and 12-month plans ($10 to $490) without saying:
  - who sells;
  - on what terms;
  - what happens if the feed stops;
  - whether or how money comes back;
  - what is done with the user's data.
- **Scenario:**
  - A user pays $490 for Team for 12 months. In month 2 the Telegram reader is banned (R12-005), and the feed for their niche dries up. They ask for their money back. Nothing written says what they are owed, and the code cannot refund: crypto, no payer address kept.
  - A Russian consumer has a statutory right to cancel a paid service at any time, paying only the seller's actual costs (Закон «О защите прав потребителей», ст. 32). That right applies if the seller is a Russian entrepreneur or company.
  - Telegram, for its part:
    - binds a bot with no policy of its own to the **Standard Bot Privacy Policy**;
    - says a bot that "do[es] not comply with it in practice" "will be terminated" (Bot ToS §4).
  
    That policy promises a user a copy of their data and its deletion on request, answered within 30 days (§7.3 of the policy). The bot has no way to do either (R12-004).
- **Evidence:**
  - https://telegram.org/tos/bot-developers §4 ("all TPA must be bound by a privacy policy that is easily accessible") and §6.2.1.
  - https://telegram.org/privacy-tpa §7.3: "submit a request … for the timely deletion of all personal data", and "no later than 30 days".
  - 152-ФЗ ст. 18.1 ч. 2: an operator collecting data on the internet publishes its policy there (https://www.consultant.ru/document/cons_doc_LAW_61801/).
- **Fix:**
  - Write an offer/terms text and a privacy policy, the latter covering both users' and third parties' data (R12-006). Link both from `/start`, `/tariff` and the invoice screen.
  - Register the policy in @BotFather.
  - Add `/paysupport` and a stated refund rule.
  - Store what a refund would need: payer address or txid from the provider's status.
  
  Effort: M (mostly text, plus a lawyer's review).
- **Confidence:** high (absence confirmed by grep). The legal weight depends on residency.

### R12-004 [P1] No user's data is ever erased: `/stop` deletes nothing, and users, profiles, daily activity and payments are kept forever
- **Where:**
  - `src/tgparser/delivery/account.py:1224` (`cmd_stop`) only does `store.set_flag(user.id, "stopped", True)`.
  - `src/tgparser/core/store.py:732` (`prune_seen`) never touches `users`, `profiles`, `user_days` (schema comment at `store.py:208`: "Never pruned"), `payments`, `groups`, `broadcasts`, `blocked`, or the legacy `subscribers` table.
- **Category:** legal
- **What:**
  - There is no command, button or admin tool that erases a user.
  - `/stop` keeps everything, and so does a user who blocks the bot (marked unreachable).
  - The rows that hold a person's Telegram id, name, @username, language, every setting, every day they used the bot, and every payment stay for as long as the database exists.
- **Scenario:** A user writes to support: "delete my data". The admins can only edit SQLite by hand. A careless `DELETE FROM users` breaks payment settlement, because `store.pay` needs the payer row and a payment still open would never close.
- **Evidence:** `repro.py` part A:
  - `before /stop: {'users': 1, 'profiles': 1, 'user_days': 3, 'payments': 1, 'marks': 1, 'deliveries': 1, 'outbox': 0}`.
  - `after /stop` gives the same counts.
  - `after a prune 400 days on: users 1, profiles 1, user_days 3, payments 1` (marks and deliveries went with the orders).
  - The `users` row keeps `name='Анна Иванова', username='anna_secret'`.
- **Fix:**
  - Add `/forget` (or `/stop` → «удалить всё»), behind a confirmation, plus an admin `/forget <id>`. It deletes profiles, user_days, marks, deliveries, outbox rows, and the owned groups' settings. In the `users` and `payments` rows it blanks the name, username and settings, keeping only what accounting needs.
  - State retention periods in the policy (R12-003).
  - Drop the legacy `subscribers` table once it has been carried over.
  
  Effort: M.
- **Confidence:** reproduced.
- **Decision:** `docs/product/decisions.md`: "/stop keeps the user's settings and only stops delivery". That covers pausing, not erasure on request. No decision covers a deletion request. It remains a risk under:
  - Bot ToS §4.2(a)–(b): delete "upon their … request" and "when retention thereof becomes unnecessary", where "failing to comply … may lead to the immediate termination of your account, your TPA, or both";
  - 152-ФЗ ст. 21 ч. 5 (destroy within 30 days of withdrawn consent) and ст. 5 ч. 7.

### R12-005 [P1] The product reads Telegram chats with a user account and feeds them to LLMs and to paying users, which Telegram's content and API terms prohibit
- **Where:**
  - `src/tgparser/sources/telegram/adapter.py:288` stores `author`, `author_id` and `context` (the chat's earlier messages).
  - `core/llm.py`: the post and its context are sent to the providers.
  - `delivery/telegram.py:606` and `:633` (`render`): a card quotes «the post's own words», including from closed chats, flagged `texts.PRIVATE_POST` «Чат закрытый».
- **Category:** legal
- **What:** The Telegram source is an MTProto user account that reads many groups. Every message goes to an LLM for classification, and matching posts are re-published, verbatim and with the author's handle, to paying strangers. Three sets of Telegram terms speak to this directly:
  - **Content Licensing ToS:** access to user content "for any purpose other than ordinary, legitimate, and intended use of the Telegram platform as its user is prohibited". It also "firmly prohibits the scraping, indexing, harvesting, aggregation or use of data obtained from its platform to … deployment of artificial intelligence, machine learning models and similar technologies".
  - **API ToS 1.5** says the same for API clients.
  - **Bot ToS:**
    - §4.3 names "scraping public group or channel contents" among "always prohibited uses";
    - §5.2(i) forbids spreading "personal information … belonging to unconsenting third parties".
- **Scenario:**
  - Telegram's anti-spam, or a group admin's report, flags the reader account. It is banned, and the Telegram source, the biggest one, stops.
  - If Telegram links the reader to the bot that republishes its posts (same owner phone, same content), the bot and the owner's account are exposed under §5.2. A closed chat's member whose post appears verbatim in strangers' DMs is the most likely complainant.
- **Evidence:**
  - https://telegram.org/tos/content-licensing, https://core.telegram.org/api/terms (1.5) and https://telegram.org/tos/bot-developers (§4.3, §5.2).
  - `texts.PRIVATE_POST = "🔒 <i>Чат закрытый: пост откроется, только если ты в нём состоишь</i>"`: the card still carries the text.
  - `render`: "The post's own words last, in whatever room is left."
- **Fix:** This is the product's core, so the fix is an owner's choice:
  - Reduce exposure:
    - do not quote posts from closed (`t.me/c/`) chats, only a gist and the link;
    - cap or drop the verbatim quote;
    - keep the reader account apart from the bot owner's account and phone.
  - Prefer chats whose admins agreed to be read.
  - Write down that the Telegram source is at ban risk, so that nothing a subscriber paid for depends on it alone.
  
  Effort: S for the quote changes, L for the rest.
- **Confidence:** high for what the terms say; plausible for enforcement. Telegram enforces these terms unevenly. The internal feed ran this way before, which says nothing about a public, paid redistribution.
- **Decision:** `docs/product/vision.md`: "The reading side … stays". A launch turns an internal reader into a commercial redistribution service, which is what the terms name.

### R12-006 [P1] Third parties' personal data (post authors' names, handles, ids and contacts) is stored, sent abroad to LLM providers and redistributed, with no basis recorded
- **Where:**
  - `core/store.py:324` `journal`: author, author_id and text of every post read, 14 days.
  - `orders`: text and payload with author/client, 7 days.
  - `store.py:282` `blocked`: author key and name, never pruned.
  - `sources/mail/store.py` `mail_log`: last 200 letters with sender.
  - `.env.example:153–167`: model chains including free `openrouter:…:free` models.
  - `render`: the «👤 client» line and the quote.
- **Category:** legal
- **What:**
  - Each post carries someone's name or @handle, a Telegram id, and often a phone number or email in the text.
  - All of that is kept, sent to US and other foreign LLM providers (including free endpoints whose terms may allow training on inputs), and delivered to every matching subscriber.
  - Nothing records a legal basis, a notice, or how an author gets out.
  - A blocked author stays named forever.
- **Scenario:**
  - A client who posted «нужен дизайнер, +7 900…» in a closed chat finds the post, with the number, in a stranger's DM from a paid bot. They complain to Roskomnadzor.
  - Under 152-ФЗ ст. 10.1 ч. 2, the burden to prove that further processing of data a person made public is lawful lies with whoever spread it.
  - If the operator is Russian, the cross-border transfer to LLM providers needs a prior notice to Roskomnadzor (ст. 12), as does operating at all (ст. 22).
  - The primary database of Russian citizens' data must be in Russia (ст. 18 ч. 5). The VPS location is unknown.
  - For an EU author or user, GDPR Art. 3(2) and 14 (informing data subjects not asked directly) plausibly apply. The English UI and USD prices suggest offering to the EU.
- **Evidence:**
  - The schema comments in `store.py`.
  - `adapter.py:288–291`.
  - `repro.py` part A stores «пишите @client_handle +7 900 000 00 00» in `orders.text`, and it is quoted on the card.
  - The law: https://www.consultant.ru/document/cons_doc_LAW_61801/ (ст. 10.1, 12, 18, 22).
  - Telegram: Bot ToS §5.2(i).
- **Fix:**
  - Minimise:
    - strip phone numbers and emails from the stored and quoted text, keeping the link;
    - store `author` for dedup only as a hash where the name is not shown;
    - give `blocked` a review date.
  - Use paid LLM endpoints with no-training terms only, or say in the policy which providers receive post text.
  - Get the owner's lawyer to decide on notices to Roskomnadzor and on localization, if Russian law applies.
  
  Effort: M.
- **Confidence:** plausible. The data flow is certain from the code; the legal weight is not.

### R12-007 [P1] One Team plan feeds a group of any size, including a public one: a $49 plan can resell the whole feed to thousands
- **Where:**
  - `src/tgparser/delivery/groups.py:94` (`cmd_start`) binds any group or supergroup by the token, with no member count and no public-group check.
  - `store.active_groups` (`store.py:1057`).
  - `users.PLANS["team"]` (`users.py:308`).
- **Category:** cost
- **What:** Team gives "everything Pro has, cards at once and with no limit, into a Telegram group". Nothing limits who is in that group:
  - no member cap;
  - no check that the group is private;
  - nothing stops several linked public groups, each bought once.
- **Scenario:** A reseller pays $49, binds a public supergroup «Заказы для дизайнеров — бесплатно», and advertises it. Thousands of freelancers get the full paid feed for nothing:
  - every Plus/Pro sale in that niche is lost;
  - the bot's output becomes a public mirror of scraped chats, which raises R12-005 and R12-006;
  - one complaint about that group hits the bot, not the reseller.
- **Evidence:** `groups.cmd_start` → `store.group_bind(token, m.chat.id, m.chat.title, _bound)`. No `get_chat_member_count` or `chat.username` check anywhere under `delivery/` (grep).
- **Fix:**
  - At bind, and once a day, read `getChatMemberCount`. Above a cap (say 20–50), refuse or alert the admins.
  - Refuse a group with a public `username`, or ask the owner first.
  - State the cap in the offer.
  
  Effort: S.
- **Confidence:** high.
- **Decision:** `decisions.md` (Team): "As many groups per owner as are paid for" covers the number of groups, not their size. No decision covers size.

### R12-008 [P2] The owner's commands answer in whatever chat they are typed in, so an admin's `/users` or `/user` in a customer's group prints other users' names, @usernames and plans there
- **Where:** `src/tgparser/delivery/telegram.py:210` (`_admin_only`) checks only `m.from_user.id`, never the chat type. The commands affected are `/users` (`:3483`), `/user` (`:3522`), `/ban` (`:3544`), `/plan` (`:3584`), `/broadcast` (`:3643`), `/logs` (`:3062`), `/mail` (`:3085`) and `/last` (`:3105`).
- **Category:** security
- **What:** An admin is often a member of customers' Team groups, for support. Any owner command typed there is answered there.
- **Scenario:** Helping a Team customer in their group, an admin types `/user 123` or `/users` by habit. The whole group reads another subscriber's name, @username, id, plan, paid-until date and settings. `/logs` and `/last` would show internal lines and cards meant for admins.
- **Evidence:**
  - `repro.py` part B: `/user in a supergroup answered there: True`. `/users` in the same supergroup names «Анна» and «@anna_secret».
  - `repro2.py`, through the dispatcher: `admin /users in a supergroup -> messages sent to the group: 1 | names a user: True` and `admin /user in a supergroup -> … first line: … Пётр Секретов …`.
  - `docs/bot.md` lists these commands as "anywhere | admin".
- **Fix:** In `_admin_only`, refuse unless `m.chat.type == "private"`, with a one-line «только в личке». Effort: S.
- **Confidence:** reproduced.

### R12-009 [P2] No rate limit on commands, taps or `/support`: one account can tie up the bot's send budget and event loop for everyone
- **Where:**
  - `delivery/telegram.py` and `account.py`: nothing throttles per user.
  - `account.py:380` (`own_numbers`, behind `/me`) scans a week of orders on the event loop.
  - `account.py:357` (`support`).
- **Category:** reliability
- **What:**
  - Each command or tap is answered at once.
  - Command answers share the bot's Telegram limit (about 30 messages a second) with the outbox that carries everyone's cards.
  - `/me` costs 12 ms of the single event loop at 1,000 stored orders, and 50 ms at 5,000.
- **Scenario:**
  - A script, or a bored user, sends `/me` or `/help` in a loop from a few accounts. Answers eat the send budget, Telegram returns 429s, and cards for paying users arrive late.
  - At 20 `/me` a second, the loop is busy a full second every second.
  - `/support` cannot be used to message the admins (it shows the support usernames only), so it is not an admin-spam channel.
- **Evidence:**
  - `repro.py` part C: `own_numbers … with 1000 orders: 12 ms`, `with 5000 orders: 50 ms of the event loop`.
  - `repro2.py`: `50 x /help from one stranger in a group -> bot messages: 50`.
- **Fix:** Add a small per-chat token bucket in a middleware: drop or answer "не так часто" beyond about 1 per second, or 20 a minute. Cache `own_numbers` per user for a minute. Effort: S.
- **Confidence:** reproduced for cost and flood. The effect on card latency is plausible.

### R12-010 [P2] Invoices can be opened in bulk: about 9 open per user per hour, each polled one after another every 30 s
- **Where:** `src/tgparser/delivery/billing.py:188` (`open_invoice`) dedups only the same plan, term and group within `LIFETIME - 300` s (`:51`, `:196`). `_check_payment` (`:289`) runs serially. `texts.invoice_not_made` alerts the admins on every provider failure.
- **Category:** reliability
- **What:** One user can hold an open invoice for every plan and term (3 × 3), and for each group. Many accounts multiply that. Each open invoice is a provider call every 30 s, made serially, until it ends.
- **Scenario:** A few dozen throwaway accounts tap every price.
  - Hundreds of invoices are polled serially each cycle, and a real payment's settlement waits behind them.
  - Heleket may rate-limit the merchant key.
  - If Heleket errors meanwhile, each failed creation sends an alert, which floods the admins' chat.
- **Evidence:** the dedup `SELECT … AND at > ?` with `int(time.time()) - LIFETIME + 300`, keyed by plan, months and group (`billing.py:196`).
- **Fix:**
  - One open invoice per user: a new one supersedes the old.
  - A cap on invoices per user per day.
  - Collapse repeated `invoice_not_made` alerts.
  
  Effort: S.
- **Confidence:** high.

### R12-011 [P2] User data and the Telegram reader's session are stored unencrypted, against Bot ToS §4.4(a)
- **Where:** `core/store.py` (a plain SQLite file in WAL mode) and the Telethon session (`TG_SESSION`).
- **Category:** security
- **What:** Bot ToS §4.4(a) says, "at a minimum", to "make sure user data is always encrypted at rest and stored separately from its encryption key". The database holds users, payments, a week of orders, and 14 days of every post read, all in clear text on the VPS.
- **Scenario:** A disk snapshot, a backup copied elsewhere, or a dump (R12-012) leaks everyone's settings, payments and third parties' posts.
- **Evidence:** https://telegram.org/tos/bot-developers §4.4.
- **Fix:** Encrypt the volume (LUKS) with the key kept off the disk, or move to SQLCipher. Treat dumps and backups as secret. Effort: M.
- **Confidence:** high.

### R12-012 [P3] `scripts/dump_all.py` packs a week of every chat's messages, the journal, orders and blocked authors into an archive "to copy off the box"
- **Where:** `scripts/dump_all.py:11-12`.
- **Category:** ops
- **What:** The archive holds third parties' messages in bulk. It has no retention rule, no encryption, and no note on who may hold it. `dump-*` is gitignored, so the repo itself is safe.
- **Scenario:** A laptop with old dumps is lost or synced to a cloud drive. Bot ToS §4.3 names "large datasets" as always prohibited.
- **Evidence:** the docstring: "the archive is the one file to copy off the box".
- **Fix:** Note in `docs/operations.md`:
  - encrypt the archive (for example `gpg -c`);
  - delete it after use;
  - keep only what the question needs.
  
  Effort: S.
- **Confidence:** high.

### R12-013 [P3] The bot answers anyone in any group it is added to, even with no feed, once per message
- **Where:** `src/tgparser/delivery/groups.py` (the router for groups), `account.py:357` (`support`), and `groups.py:164` (`_greet`, GROUP_HOW sent when added).
- **Category:** ux
- **What:**
  - Anyone can add the bot to any group.
  - `/help`, `/support`, `/settings` and `/start` then answer every time.
  - The texts are fixed, so this is noise, not a way to relay content.
  - Channels are ignored (the router filters to groups), which is sound.
- **Scenario:** The bot is added to a large group as a joke, and members spam `/help`, so the bot posts there repeatedly. This adds to R12-009.
- **Evidence:** `repro2.py`:
  - `stranger /support in a group with no feed -> 1 message(s)`, and the same for `/help`, `/settings` and `/start`;
  - `50 x /help … -> 50`;
  - `stranger became a user: False`.
- **Fix:** In a group with no bound feed, answer only `/start <token>`, and say GROUP_HOW once a day at most. Or leave a group that binds nothing within a day. Effort: S.
- **Confidence:** reproduced.

### R12-014 [P3] `/settings` in a Team group shows the payer's full Telegram name to every member
- **Where:** `src/tgparser/delivery/groups.py:131` → `texts.group_who` (`texts.py:872`): «Ленту этой группы настраивают {name} (владелец)…».
- **Category:** ux
- **What:** Any member, or anyone added later, sees who paid. The payer was never told this name is shown.
- **Scenario:** A company group: the manager who paid did not expect to be named in a group of contractors. This is minor.
- **Evidence:** the quoted text.
- **Fix:** Say «владелец» (or the @username only if the owner agrees), or mention it at bind. Effort: S.
- **Confidence:** high.

### R12-015 [P3] Free trials can be farmed with new Telegram accounts
- **Where:** `core/users.py:312` (`TRIAL_PLAN, TRIAL_DAYS = "plus", 5`) and `store.finish_setup` (`store.py:921`).
- **Category:** cost
- **What:** Every new Telegram id gets 5 days of Plus at its first «Готово». Nothing ties trials together.
- **Scenario:** A user rotates a few spare accounts to stay on Plus. The gain is small: Plus is one profile with no delay or cap, and switching chats is tedious.
- **Evidence:** the code quoted.
- **Fix:** Accept it for now. If it shows in `/stats`, give no trial to accounts younger than some age (Telegram ids rise with age), or require a payment method. Effort: S.
- **Confidence:** high.

### R12-016 [P3] Banning a user does not stop the Team groups they pay for
- **Where:** `core/store.py:1057` (`active_groups`) filters on presence, rights and the group's plan, but not on the owner's `banned` flag. `Gate` turns away only the banned person's own updates.
- **Category:** correctness
- **What:** An admin bans an abuser, for example the reseller in R12-007. Their group keeps getting every card until its plan ends.
- **Scenario:** Ban as the answer to a public mirror group: it does nothing to the mirror.
- **Evidence:** `SELECT * FROM groups WHERE chat_id IS NOT NULL AND present = 1 AND can_post = 1`.
- **Fix:** Exclude groups whose owner is banned, or have `/ban` offer to end their groups. Effort: S.
- **Confidence:** high.

### R12-017 [P3] Kept without use: the legacy `subscribers` table, `users.settings`, the `broadcasts` texts and the users' names, forever
- **Where:** `core/store.py:74-76` (`subscribers`, read once and never dropped), the `users.settings` column after profiles, and `broadcasts` (never pruned).
- **Category:** maintainability
- **What:** Personal data that serves no current purpose stays. It adds to what R12-004 would have to erase.
- **Scenario:** A data request or a breach covers more than it needs to.
- **Evidence:** the schema comments.
- **Fix:** Drop `subscribers` after the carry-over, and blank the old `settings`. Effort: S.
- **Confidence:** high.

### R12-018 [P3] Nothing records which admin looked up which user
- **Where:** `delivery/telegram.py` (`cmd_user`, `cmd_users`, `cmd_logs`, `cmd_last`).
- **Category:** security
- **What:** `/user`, `/users`, `/logs` and `/last` leave no trace, and with two support accounts there is no audit.
- **Scenario:** A data-subject request ("who saw my data?") cannot be answered.
- **Evidence:** reading. There is no `log.info` in these handlers naming the viewer.
- **Fix:** One `log.info("admin %s viewed user %s")` per lookup. Effort: S.
- **Confidence:** high.

## Checked and found sound
- **Plan limits against crafted buttons.**
  - In `repro2.py`, a free user tapped `u:e:add:vacancy:dev`, `u:e:go:new`, `u:e:add:order:design`, `pay:grp:0:team:1`, `pay:ok:1` and `u:g1:go:menu`. Every tap was refused or redrawn, and the user kept 1 profile on `free`.
  - `add_profile` and `account._add` check `allows(plan).profiles`.
  - A profile id belonging to another user is rejected: `view`, `save_settings` and `drop_profile` are keyed by user id.
- **Free plan's delay and daily cap.** Both are enforced in `_queue`, reposts included, and re-checked at send time in `_send_row` (`gets_cards`, `takes_messages`). The 5-card sample at setup goes once (`_sample`).
- **Group settings.** Each tap is checked with `may_edit`: the owner, or a current admin via `getChatMember`. Taps carrying a group id are validated against the user's own groups.
- **Group payments.** Paying for someone else's group is refused. Test invoices from the stub are admin-only.
- **No group enumeration.** `/start g<id>` gives the same answer for a missing group as for one the user may not edit.
- **Cross-user leaks on cards.**
  - A card carries no other subscriber's data.
  - «Отписал» marks are per viewer.
  - «Беру» names (`takes.name`) are shown only in that group's own chat, and pruned with the orders.
  - `cb_pitch` refuses taps in groups.
- **`/me`.** It shows only the caller's numbers, computed from the shared orders against their own profiles.
- **`/broadcast`.**
  - It is admin-only and goes to `store.audience()`: users with `user_id > 0`, reachable, not stopped, not banned. It never goes to groups.
  - No user-controlled text reaches another user: support does not relay, and there is no user-to-user message path.
- **Escaping.** Names are HTML-escaped in admin texts (`html.escape` in `group_who` and in the `/user` and `/users` rendering).
- **Logs.**
  - `core/logs.py` keeps 300 lines in memory only.
  - Lines carry user ids, not names or post text. The format says "Never the payload".
- **Channels.** The bot cannot be bound to a channel (the router filters to groups and supergroups).
- **Retention of claims and the journal.** Orders, marks, deliveries, takes, outbox and the journal are pruned (`prune_seen`, `JOURNAL_DAYS = 14`).

## Questions for the owner
- **The seller.**
  - Who is the seller: a person or a company, and resident where?
  - Is Russia (and Belarus, Ukraine) a market?
  
  This decides whether 282-ФЗ's crypto ban and 152-ФЗ apply (R12-001, R12-006).
- **Payments.**
  - Stars, crypto, or both? Heleket lists RU, BY, UA and US as not served (R12-001, R12-002).
  - Has Heleket confirmed in writing that it will serve this merchant and these payers?
- **Paperwork.**
  - Who writes the offer/terms and the privacy policy, and who is named as seller and contact (R12-003)?
  - What is the refund rule: none, pro-rata, or full within N days?
- **Erasure and retention.**
  - Should a user be able to erase their data themselves?
  - What must be kept for accounting, and for how long (R12-004)?
- **Russian data rules, if 152-ФЗ applies.**
  - Notify Roskomnadzor as an operator?
  - Notify the cross-border transfer to LLM providers?
  - Where is the VPS, given the localization rule?
- **Third parties' posts.**
  - Is quoting other people's posts verbatim acceptable, in particular from closed chats?
  - Should phone numbers and emails be shown or stripped (R12-005, R12-006)?
  - Are free LLM endpoints that may train on inputs acceptable for third parties' text?
- **Team groups.**
  - What member cap, if any?
  - Are public groups allowed (R12-007)?
- **GDPR.** Are EU users a target? English UI and USD prices suggest so, which would make GDPR Art. 3(2) plausible.
- **Rate limits.** Is a per-user limit wanted, and what answer should a user get when they hit it (R12-009)?

## Noticed outside my scope
- R08: no database backup is described or taken. The journald retention of log lines is unset.
- R04: `/start g<id>` makes a `getChatMember` call per attempt, and it can be repeated freely.
- R09/R10: `seen_user` writes a `user_days 'used'` row for activity in a group (`in_dm=False`), so per-person usage counts include group taps.
- R01: `payments` keeps no txid or payer address, so a dispute or refund cannot be traced (`detail` is the provider's status only).
- R07: the terms of Reddit, HN and the job boards on redistributing posts verbatim to paying users were not checked.

## Appendix: personal-data inventory

**About users:**

| What | Where | Kept | Who sees it |
|---|---|---|---|
| Telegram id, name, @username, lang, joined/active, flags, plan, paid_until | `users` | forever | admins (`/user`, `/users`); the group's members see the payer's name (R12-014) |
| Settings per profile | `profiles` (+ old `users.settings`) | forever | the user; admins |
| One row per day used / reached | `user_days` | forever | admins in `/stats` (aggregated) |
| Payments: plan, months, USD, invoice id and URL, provider status | `payments` | forever | admins |
| «Отписал» marks, deliveries | `marks`, `deliveries` | with orders (max(7 d, dedup window)) | the user's own card |
| «Беру» taker's name | `takes.name` | with orders | that group's chat |
| Team group: chat id, title, owner, token, plan | `groups` | forever | owner, group admins |
| Broadcast texts | `broadcasts` | forever | admins |
| Old subscriber list | `subscribers` | forever | nobody (unused) |
| Log lines (user ids) | memory ring (300) plus journald | until restart, or journald's retention | admins (`/logs`) |

**About third parties:**

| What | Where | Kept | Who sees it |
|---|---|---|---|
| Post authors: handle or name, sender id, the text (often with phone or email), previous messages as context | `journal` | 14 days | admins |
| The same | `orders` | 7 days | admins |
| The same | cards | indefinitely, in recipients' chats | every matching subscriber and group |
| The same | LLM providers | per their terms | the providers |
| Blocked authors: key and name | `blocked` | forever | admins |
| Mail senders | `mail_log` | last 200 letters | admins |
| Every chat's messages | `dump_all.py` archive | until deleted | whoever holds the archive |
