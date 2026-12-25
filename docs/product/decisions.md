# Decisions taken without the owner

The owner answered the big questions on 2026-11-16 (see [vision.md](vision.md))
and asked that whatever comes up after be decided the simplest way in the
spirit of the vision, and written down here so it can be changed in the
morning. Every agent that takes such a decision adds a line here, in the same
commit as the code.

Format: **what was decided** — why, and what to change if the owner disagrees.

## Taken while writing the vision

- **No language filter.** — The owner did not pick it among the filters;
  orders in any language reach the users of their niche.
- **LinkedIn vacancies that are only a title, a company and a place are
  delivered to the vacancies section as a short card with the link** (today
  they are dropped as `title_only`). — For someone looking for a job the link
  is the point, and LinkedIn alerts are most of the vacancies. Orders that are
  only a title are still not delivered.
- **No «исходный текст» button; the original text is folded inside the card
  instead.** — The owner kept only «Отписал» among the buttons. The full text
  still matters when the client deletes the post.
- **Doubtful posts (today's tier B: no reject reason, but no verbatim proof of
  the work) are not sent to users.** They are stored, counted and visible to
  admins in `/last`. — Users judge a feed by its worst cards; nothing is lost,
  since it is counted.
- **Unpaid work is filtered out for everyone**: free test tasks, "for a review
  / for experience", equity, a revenue share or commission alone. — It was on
  the team's «Не берём» list and no freelancer's feed is better for it.
- **Orders from Russia and Belarus, and in rubles, are no longer special.**
  Their country and currency are read like any other's and each user decides
  with the country/currency filter. The old routing of RU/BY vacancies to DMs
  only goes away.
- **A post whose sub-niche cannot be told goes to every user of its niche.**
  — Better a card slightly off than an order nobody sees.
- **No group or topic feeds** (`/bind` goes). — The product replaces the team
  feed; an admin who wants everything picks every niche in their own settings.
  (A paid group feed came back on 2026-11-20 as Team: see
  [Team](#team-a-feed-into-a-group). Topic feeds are still out.)
- **Existing DM subscribers get one message inviting them to set up**, and
  nothing until they do. — The old feed was tuned to the team's profile, which
  no longer exists.
- **After setup, up to 5 matching posts from the last 24 hours are sent**, with
  a line saying these are the last day's. — Shows value at once.
- **/stop keeps the user's settings** and only stops delivery; /start again
  resumes with them.
- **Commands for users**: `/start`, `/settings`, `/pause`, `/resume`, `/me`
  (personal statistics), `/help`, `/stop`. Admin commands stay as they are;
  admins are users too and get their own feed the same way.
- **The budget filter applies to orders only**; vacancies are filtered by
  section, niche and country/currency. A salary filter can come later.
  (It came: see [After the product: metrics, vacancy filters and the UX
  pass](#after-the-product-metrics-vacancy-filters-and-the-ux-pass).)

## Taken during implementation

<!-- Agents: append below, one bullet per decision, newest last. -->

- **M1: a removed setting still in `.env` warns and is otherwise ignored**
  (`config.REMOVED`: the `SCORE_*`, `REPLY_*`, `MODEL_SCORE`, `MODEL_REPLY`,
  `VACANCY_CHECK`, `PROFILE_DIR`, `LLM_HEDGE_AFTER` settings), one log line
  naming them all, even when the old value was invalid (a `SCORE_MIN` of
  "five" used to stop the start). — A deploy must not stop over a line the
  operator has not got round to deleting. To make them fatal instead, raise
  in `config.validate` where it warns.
- **M1: the hedged race between models went with the score and the draft**
  (`LLM_HEDGE_AFTER`). It only paid for calls with a deadline, which were
  those two; stage 1 and stage 2 wait out a slow model as they always did. —
  To bring a deadline back for a new per-order call, it is in the history of
  `core/llm.py` before M1.
- **M1: data an older version wrote stays readable, and nothing writes it**:
  the journal's `score` and `reply` columns, the orders' score and reply
  payload keys, the `hidden`, `replies` and `failed` counters (still labelled
  in `/stats`), and the `🙈 Не доставлено` line `/last` draws on a hidden
  order. — The production database keeps a week of orders and every counter;
  nothing is dropped. Delete the labels once no day in range has them.
- **M1: a button an older card carries that nothing handles any more (the
  draft's) is answered «Эта кнопка больше не работает»**, by a catch-all
  callback handler, and the `/start text_…` link on older cards is answered
  that it no longer works and subscribes nobody. — A tap must not spin or
  quietly subscribe someone. Remove both once no card older than M1 is in a
  chat that matters.
- **M1: `docs/order-scoring-plan.md` and `docs/scoring.md` were deleted; the
  other design-history plans are left as written.** — They describe how the
  code got here and are dated; scoring and the source-text link no longer
  exist to be read about.
- **M1: the stage prompts were changed only where a removal required it.** —
  They still speak of "the team" and "work we take"; rewriting them for three
  niches is M2's, measured with `scripts/eval.py`.
  (Replaced by M2: the prompts were rewritten for the three niches and no
  longer speak of a team.)
- **M1: the `targets` table is left in an existing database with its rows and
  is no longer created or read.** — Dropping it gains nothing and loses the
  record of where the team's feed went. Drop it in a later migration if
  wanted.
- **M1: a staff vacancy hired in Russia or Belarus keeps its marker on the
  card (`· РФ`, `· Беларусь`, `· в рублях`) and goes to every DM subscriber
  like any other vacancy.** — It used to be kept out of the team's vacancies
  topic; with no topics, the marker is all that is left. M4's country filter
  is where to act on it.
  (Replaced by M2: no card carries the marker; each user's country and
  currency filter, M3–M4, took its place.)
- **M1: with nobody subscribed, a card is stored and counted, the log names
  `/start`, and the admins get one alert a day** (in memory, so a restart may
  repeat it). — Silence otherwise looks exactly like a quiet day.
- **M1: a DM that blocks the bot is unsubscribed on the spot and the admins
  are told whose it was.** — The same as a gone destination before. With many
  users it will be noise; M3 or M5 should turn it into a counter.
  (Replaced by M3: the user is marked unreachable and counted
  `user:unreachable`, and no admin is alerted.)
- **M1: dedup keeps orders and vacancies apart, and a clean order is never
  folded into a doubtful card** (`pipeline.FOLDS_INTO`: A into A, B into A or
  B, V into V; the hash check before stage 2 folds into A only). — A repost
  folded into a card nobody was sent would be lost. M4's sections and
  per-user matching may want orders folded across tiers differently.
- **M1: a doubtful card is journalled with `card.held = "doubtful"`, drawn by
  `/last` as «🤔 Спорное — подписчикам не уходит», and `scripts/eval.py`
  counts a tier-B answer as no delivery.** — The bot sends it to nobody, so
  the eval measures what users get; recall figures from before M1 counted B as
  delivered and are not comparable. To count B again, drop the
  `UNSENT_TIERS` check in `eval._delivered`.
- **M1: the daily recap still goes to every DM subscriber, with the whole
  service's numbers.** — Unchanged from before; who gets which report is M5's.
  (Replaced by M3, which sent it to every user who gets cards, and then by
  M5: it goes to the admins alone.)
- **M2: no card is marked «РФ», «Беларусь» or «в рублях» any more, and
  `llm.PRIVATE_MARKETS` is gone.** An older order whose payload still carries
  `market` keeps it, and nothing draws it. — Country and currency are facts
  each user filters on (M4); a marker would repeat the filter's work for
  everyone.
- **M2: `DROP_REASONS` is gone and every reject reason is dropped.** — Its one
  use was keeping vacancies out or in, and some reasons as a doubtful card
  nobody is sent; vacancies are a section now, always wanted, and the journal
  keeps every rejected post with stage 2's answer for whoever wants to read
  them. An `.env` that still sets it starts with the warning of
  `config.REMOVED`. A doubtful card (tier B) is now only an order with no
  verbatim quote of its work.
- **M2: `not_dev` is `not_niche`; `closed` and `no_pay` are new reasons.**
  Counters of older days keep `rej:not_dev` and `rej:vacancy`, which `/stats`
  labels «(старая причина)»; an answer that still says `not_dev` is read as
  `not_niche`, and one that names `vacancy` as a reason as the vacancy
  section. The unpaid reason is `no_pay`, not `unpaid`, because the mailbox's
  header filter already counts questions that name no pay in `rej:unpaid`.
- **M2: `no_pay` is work paid nothing in money** — for free, for a review or
  a portfolio, a free test or a contest in place of pay, equity or a revenue
  share or commission alone. A paid order or vacancy that also asks for a test
  task is delivered, with the unpaid test among its red flags. — A test task
  is how most staff hiring works; rejecting every post that mentions one would
  empty the vacancies.
- **M2: a vacancy needs no verbatim quote of the work; an order still does.**
  — As before M2: a vacancy's role is the work, and a LinkedIn listing has
  nothing else to quote. A vacancy turned away for a reason is dropped like
  an order.
- **M2: `section` alone does not make an answer with `is_order: false` an
  offer of work; a reason still does.** — Every answer carries a section, a
  job seeker's CV included, so it says nothing about whether work is offered.
- **M2: stage 2's quote is `evidence`, no longer `dev_evidence`.** — It proves
  a design or a video as much as code. Journal rows from before keep the old
  key.
- **M2: the niches of a post are stored as `{niche: [sub-niche, …]}`**, so a
  post spanning two niches carries both, a niche whose sub-niche cannot be
  told carries `[]`, and the matching can tell "this niche, any sub-niche"
  from "this sub-niche". Sub-niche keys are unique across the catalog, and a
  sub-niche the model files under the wrong niche is moved to its own. — The
  simplest shape that holds every case the vision names.
- **M2: a post the gate passes with no niche of the catalog is still
  delivered, stored with `niches: {}` and counted `no_niche`.** — Until M4 it
  goes to every DM subscriber like any card. M4 should send it to every user
  who has its section on, in the spirit of "a post whose sub-niche cannot be
  told goes to every user of its niche"; change that there if the counter
  shows many.
  (Replaced by M4: such a post reaches no user; it is stored, counted and
  shown to the admins by `/last`. Replaced again by the owner: a niche is
  required, see the last entry.)
- **M2: the model copies the pay as written and the code works out the
  dollars** with a fixed table of approximate rates (`facts.RATES`), the
  budget's own currency mark before the model's code. — A model is no good at
  sums; the filter's thresholds are coarse. The prompt no longer asks for
  "(≈ $…)" in the budget; the card adds it instead.
- **M2: a rate is read as a month of it for the dollar figure**: hourly ×160,
  daily ×21, weekly ×4.33, monthly as is, yearly ÷12. "300$/month" is $300,
  "$40/hour" $6 400. — One number an hourly and a fixed-price order can both
  be held against; the unit is kept in `budget_per` should M4 want to treat
  rates apart.
- **M2: a range counts by its top** ("$750–1500" is $1 500), and a budget with
  a figure but no currency anywhere ("40к" with no currency from the model)
  has no dollar figure — it is treated as naming no budget a filter can
  compare. — The filter asks whether the client could pay a user's minimum.
- **M2: a vacancy's salary is in `budget` like an order's budget**, with
  `budget_usd` read the same way; `company`, `work_format` and `location`
  are kept for vacancies only and are null on an order. — One key for the pay
  is one rule for the model to follow; the section says which it is.
- **M2: `country` is where the post says the client or the job is, never the
  currency or the language**, for orders as well as vacancies; the currency
  is its own fact. — Each user's filter acts on both, so neither has to stand
  in for the other.
- **M2: the card shows the niche under the title, the pay in dollars beside a
  budget in another currency, and a vacancy's company, format and place.** A
  vacancy that names no salary says nothing of it. — The least of the M4
  card that makes the new facts visible now.
- **M2: a title-only LinkedIn vacancy is a vacancy's card** (`rej:title_only`
  is an old counter now), and its card says «В письме только должность,
  компания и место: описание вакансии — по кнопке «Пост»». **A title-only
  contract is still an order's card, as it has been since the LinkedIn
  alerts came in.** — The vision's line that "orders that are only a title
  are still not delivered" does not match the code it describes: a LinkedIn
  listing whose title says contract, freelance or fixed-term has made an
  order's card all along (they are few, and the title itself says there is
  paid work). Kept, so no order is lost by M2; to stop them, reject them in
  `pipeline.stage_2_outcome` when `Post.title_only` and the section is
  `order`.
  (The card's line was reworded in the review: «Это только заголовок
  вакансии — описание по кнопке «🔗 Открыть пост»», or «заказа».)
- **M3: a niche turned on is taken whole** («✅ Все направления» on the next
  screen), a tap on one of its sub-niches narrows it to that one, and taking
  the last one off makes it whole again. — The fastest setup is the one where
  «Дальше» is already right, and "none of this niche" is turning the niche
  off, a screen before; no screen can be left in a state that sends nothing.
- **M3: every tap is saved at once, there is no draft.** A part of
  `/settings` has «Назад» back to the menu and the line «Изменения
  сохраняются сразу»; a set-up user cannot tap away their last section or
  niche (answered «Выбери хотя бы один…»). During setup nothing is sent
  anyway, so a half-made choice costs nothing; «Дальше» past an empty
  question is refused instead. — One copy of the settings, always whole once
  set up, and a screen drawn from it after any restart. A «Сохранить /
  Отмена» pair would need a draft column and a rule for abandoned drafts.
  (Changed in the review: a part of one screen is left by a plain «Готово»
  back to the menu, and the line is gone; every tap is still saved at once.)
- **M3: the countries and currencies are left out in pairs**: Russia and
  RUB, Belarus and BYN, Ukraine and UAH, Kazakhstan and KZT, one button each
  (`users.MARKETS`), stored as two lists of codes. A left-out pair is drawn
  🚫 instead of its flag. — The vision's own example is "no clients from
  Russia, no pay in rubles"; the lists are kept apart so that a currency-only
  choice is a line in `MARKETS` later, not a migration.
- **M3: the budget step is skipped for a user with orders off**, and so is
  its part of the menu and its summary line. — The budget filter applies to
  orders only (decided with the vision); asking it of a vacancies-only user
  is a question with no effect.
- **M3: `/resume` undoes `/stop` as well as `/pause`; `/start` undoes `/stop`
  only**, and shows the menu, still paused if the user was. — Whoever types
  `/resume` wants the cards back; `/start` is "the bot again", and a pause
  the user set is theirs to lift, which the menu offers in one tap.
- **M3: «Готово» on the summary also clears `/stop`.** — Finishing setup is
  asking for cards.
- **M3: the old feed's subscribers are carried over at every start with
  INSERT OR IGNORE, and `subscribers` is never written or dropped.** — Safe on
  the production database: nothing is lost, a rerun changes nothing, and a
  rollback to the version before still finds its list. Drop the table in a
  later migration once the rollback window is past.
- **M3: the invitation is marked sent before it goes** — at most once, never
  twice; one lost to a crash mid-send is not resent. A legacy user who
  pressed /start on their own before it went is not invited, and under
  `DRY_RUN` nobody is, or is marked. — The vision says one message; a second
  one after a restart is the failure people notice.
  (Changed in the review: it is queued in the outbox in the transaction
  that marks it, so a restart sends on from the queue rather than losing it,
  still at most once; whoever has set up by their turn is skipped.)
- **M3: a user who blocked the bot is marked unreachable, counted
  `user:unreachable` once, and not alerted** (M1 unsubscribed them and
  alerted each). Any message or tap from them makes them reachable again. —
  With many users an alert each buries the alerts that matter; the owner's
  view (M5) reads the count and the table.
- **M3: an admin is never turned away by a ban.** — The owner must not be
  able to lock themselves out; `/ban` is the owner's own command (M5).
- **M3: a plan decides which sections, how many niches and whether the
  budget and country filters are offered** (`users.Allows`); `free` allows
  all of it and is the only plan. *(Replaced by [Plans and paying for
  them](#plans-and-paying-for-them): a plan now decides how many profiles,
  how late and how many cards a day.)* A plan name the code does not know is
  treated as `free`. — The smallest set of levers a paid plan could pull
  without the screens changing; what it costs is M5's and later.
- **M3: the daily recap goes to every user who gets cards**, as it went to
  every DM subscriber, and `/help` no longer mentions it to users (only the
  admins' part does). — Who gets which report is M5's; until then the branch
  keeps M1's behaviour with the new recipients. Make it admins-only in M5.
  (Replaced by M5: the recap goes to the admins alone.)
- **M3: «Отписал» is still shared until M4** — every copy shows who marked
  it, now to every user who got the card. `/help` describes it as "mark that
  you wrote", true before and after M4. — Personal marks are M4's; nothing is
  deployed between the two.
  (Replaced by M4: «Отписал» is each user's own mark, and no card names who
  wrote.)
- **M3: the user's `/help` names «Пост» and «Отписал» only**; «Блок», the
  shared marks and the recap are in the admins' part. — A user is not shown
  what only admins can do.
  (The post's button reads «🔗 Открыть пост» since the review.)
- **M3: the catalog label «Карточки и инфографика для маркетплейсов» is now
  «Карточки для маркетплейсов».** — Forty characters are cut off on a phone's
  button; the key (`marketplace`) and what stage 2 is told fall under it are
  unchanged.
- **M3: the sections are «📝 Заказы» and «💼 Вакансии»** on every screen; 💼
  is the icon a vacancy's card already opens with. A chosen section or niche
  shows ✅ in place of its icon.
- **M4: a post with no niche of the catalog (`niches: {}`, counted
  `no_niche`) reaches no user**; it is stored, counted and shown to the admins
  by `/last`. M2 had left it going to everyone and suggested every user of
  its section. — A card outside every niche a user picked is the off-topic
  card the niches exist to keep out; the counter says when the prompt stops
  naming niches. To send them to every user of their section instead, make
  `match.fits` pass the niche filter when the post has none.
  (Replaced by the owner: a niche is required, see the last entry.)
- **M4: what a plan does not offer is not applied in the matching** — a plan
  without the budget and country filters is matched without them, whatever
  the settings kept, and only the sections and the first niches it allows
  count. — The settings outlive a plan change; what the screens no longer
  offer must not keep filtering unseen. `free` allows everything, so nothing
  changes today.
- **M4: «Отписал» is each user's own mark** (`marks`, keyed by order and
  user): the button turns into «✅ Отписал» on the tapper's card alone, and
  no card names who wrote. — The users are strangers who each got the card,
  not a team splitting clients; one user's mark must not tell another the
  client is taken.
- **M4: `/stats` counts `pitched` per mark, not per order** — two users who
  wrote to the same client are two, under the order's feed and on the
  order's day as before. — The question it answers became "how often do
  users go for this feed's orders"; per order it would stop growing at the
  first mark. The old shared `orders.pitched` column is no longer written and
  stays readable (`scripts/dump_all.py`).
- **M4: a repost edits no card.** It is folded into the order, counted
  `dupes`, and its link shows on the cards that go out after the fold and on
  `/last`. — With a copy per user, one repost cost an edit per user and
  Telegram's limits went on edits that said nothing new; the dead-first-link
  case is what `/last` is for.
- **M4: «Блок» and the block line are on admins' own cards only**; a block
  redraws the tapped copy and the admins' copies, never a user's. — A user
  cannot block, and who blocked whom is not theirs to see.
- **M4: the card opens with its title in bold, then «📝 Заказ · niche»**, the
  pay, two or three sentences of the retelling, the stack and flags, who and
  where, and the post's own words folded at the bottom, cut with «…» to fit.
  An order with no budget says «💰 Бюджет не указан». A post with more than
  ten copies numbers ten links and counts the rest. — The title is what
  a phone shows in the chat list and the notification; the section reads as
  a tag under it, not a prefix in front of it.
- **M4: a title-only vacancy folds its listing**, the lines the alert had,
  under the note that the rest is behind «Пост». — It is what the letter
  said, and costs nothing folded.
  (Changed in the review: it folds nothing — the listing was the title, the
  company and the place the card already shows.)
- **M4: every card goes through one persistent queue, the `outbox` table**,
  one row per user, written before anything is sent; `deliveries` is written
  in the transaction that takes a card off it. A post leaves `pending` once
  its card is queued: the outbox is on disk, and a restart sends on from it.
  — Five hundred users are five hundred messages under Telegram's thirty a
  second; a loop of sends in the pipeline held the post for minutes and
  lost the rest of the loop to a restart. The one window left is a process
  killed between Telegram taking a card and that transaction: the card is
  sent again rather than lost.
- **M4: `SEND_RATE` is 25 a second by default**, spaced evenly, and one a
  second in a chat; "retry after" holds every send. — Under Telegram's
  "about 30", with room for commands, alerts and `/last`, which do not go
  through the outbox.
- **M4: orders take turns in the outbox** (the first card of each, then the
  second of each), and cards always go before `OUTBOX_BULK`, the priority
  M5's broadcast is to be queued at. — A new order must not wait behind the
  previous one's whole audience, and an announcement must never delay a card.
- **M4: a card is drawn when its turn comes, not when it is queued** — its
  reader's own «Отписал», an admin's «Блок», every link by then. A reader
  who paused, stopped or was banned since is skipped (`delivery:skipped`).
- **M4: failures in the outbox** — Forbidden (or "chat not found") marks the
  reader unreachable at once and drops what was owed to them; any other
  BadRequest is given up on at once; anything else is tried after 5 s, 30 s,
  2 min, 10 min and 30 min, then given up on. A card given up on is kept as
  `lost`, counted `undelivered` per feed and `delivery:lost`, shown in
  `/status` and `/last`, and the admins are told once per order. — About an
  hour covers a Telegram outage; past that the card is stale anyway.
- **M4: the recap still goes straight to every active user**, not through
  the outbox. — It is M5's to send it to admins only; until then it is one
  message per user a day.
  (Replaced by M5: the recap goes to the admins alone.)
- **M4: `/me` shows the last 7 and 30 days, today included**: the cards, by
  section and by niche, and how many times «Отписал» was pressed — one line
  each, numbers first. A card counts under the post's niches that are the
  user's own, so the niche lines can add up to more than the cards. The
  numbers are `user_days`, written with each delivery and mark and never
  pruned, so M5's product metrics read the same rows.
- **M4: after setup, the newest five matching posts of the last 24 hours,
  shown oldest first** under one line, or one line saying there were none;
  queued in the outbox as a batch of the user's own, the line first. — The
  user sees at once what their feed will look like; the newest five, because
  the oldest of a day are the most likely to be taken already, and oldest
  first, because a chat reads downwards and the newest belongs at the bottom.
- **M4: `/last` says where each card went** — «📤 получили N · в очереди M ·
  ⚠️ не доставлено K», or «📭 Никому не подошло» — from `deliveries` and the
  outbox; a doubtful card or one with no niche says why instead. — With
  every card matched per user, "did anyone get it" is the question an admin
  asks of a card, and the answer is on the card.
- **M5: "active" is a user who got a card or used the bot — wrote to it or
  tapped a button — on one of the days**, and "this week" is the last 7 days,
  today included, as in `/me`. The gate writes a `used` row in `user_days`
  once a day per user; `users.active` keeps only the last moment and could
  not answer for a past range (the recap's yesterday). — Getting a card is the
  product working; opening the bot is a person still there. To count only one
  of them, change the `kind IN ('cards', 'used')` in `store.user_counts`.
- **M5: `/users` spreads the users who get cards over sections and niches**,
  from their settings, not everyone who ever pressed /start. — It answers
  "who is the feed for now"; a stopped or blocked user's choice says nothing
  of it. The states (paused, stopped, unreachable, banned) are counted on
  their own beside it, so one user can be in two.
- **M5: a broadcast goes to every user who has not stopped the bot, been
  banned or blocked it — paused and not yet set up included**
  (`User.takes_messages`, `store.audience`), counted when «Отправить» is
  pressed, not at the preview. — A pause is of the cards; /stop says «больше
  ничего не присылаю»; and someone who has not finished setup is the one an
  announcement most often is for. To leave paused users out, add `paused = 0`
  to `audience` and the property.
- **M5: `/broadcast <text>` is one message, the text after the command**,
  with its bold, italics and links (`Message.html_text`), up to 3800
  characters, no pictures. The preview is one message — a line saying how
  many will get it, a rule, the text — with «📣 Отправить» and «Отмена»; the
  draft is a row of `broadcasts`, so a tap after a restart still finds it.
  Users get the text alone, with no buttons and no link preview, like a
  card. — The simplest flow with nothing kept in memory between two messages.
- **M5: a broadcast is reported once, when the outbox has none of it left, to
  the admin who sent it** — delivered of queued, given up on, skipped — and
  `/status` shows one going out. The counts are kept in `broadcasts`, written
  in the transaction that takes each row off the outbox. — A report that
  comes by itself is the one that gets read; no command to remember.
- **M5: a message that is not a card is checked against its reader when its
  turn comes too**: a broadcast is skipped for whoever stopped, was banned or
  blocked the bot since, the line over the first cards for whoever no longer
  gets cards, and either for somebody who is no user at all. Counted
  `delivery:skipped`, like a card. — M4 left body rows unchecked; a ban must
  hold for the broadcast that was already queued.
- **M5: `/ban` drops what was queued for the user at once** (counted
  skipped), and `/unban` does not bring it back; the user is not told either
  way — they find «Доступ к боту закрыт» at their next command. Only someone
  who pressed /start can be banned. An admin cannot: the gate lets admins
  through anyway, and `/ban` says so rather than pretending. — The queue
  `/status` shows is then what will go; a card a day late is stale anyway.
- **M5: `/plan` takes the plans `users.plans()` names — `free` alone — in any
  case**, and answers anything else with that list; `/plan <user>` alone shows
  the plan. — Groundwork only: a paid plan is an entry in `users.PLANS`.
- **M5: the loss alert's "once per order" is kept by the outbox's own lost
  rows**: `store.outbox_lost` says whether the row is the first lost of its
  order (a card) or of its batch (any other message) still on disk, and only
  that one is told. A broadcast's losses are not alerted — its report says
  them. — No new state, and a restart no longer repeats it; it would again
  only after the order is pruned, a week on.
- **M5: the daily recap goes to the admins alone, straight, not through the
  outbox, with the product block as its first message.** — Users have `/me`;
  the admins are a handful and a few messages a day each is nothing to
  Telegram's limits.
- **M5: the product block is a message of its own, before the totals**, in
  `/stats`, `/stats N` and the recap: users (all, new and of them set up,
  active, got a card), the states now, the cards delivered and «Отписал»
  pressed and the share, in all and by section and niche, then what was not
  delivered and what was skipped. The share is the period's marks over the
  period's cards — a mark counts on the day of the tap. Cards lost are the
  feeds' `undelivered`; other messages lost, `delivery:lost` less those. —
  `/stats <platform>` and `/stats <key>` stay as they were: the product is
  not a platform's.
- **M5: the words of the owner's commands are in `texts.py`**, with the
  users' screens, though they are admins' texts — `/user` shows a user's
  settings in the very lines of their own summary, and `/me`'s numbers. The
  rest of the admins' texts (/status, /stats, alerts) stay in `telegram.py`.
- **M5: `/users` lists the ten newest users**, and `/user` finds one by id or
  by username in any case; two users who held one username in turn: the one
  active last.

## Taken in the final review

- **Review: a page of the outbox holds one row per chat** — each chat's next
  row by priority, turn and id — and when nothing on it can go yet, the page
  is read once more before waiting. — A reader with many cards owed was
  filling the page with rows that had to wait a second each, and the rest of
  the readers waited behind them; 100 orders for 40 readers went at 13 a
  second instead of 25. Per-chat pacing is unchanged.
- **Review: an order whose card reaches nobody is no fold target** — hidden
  by an older version, or with no niche (orders from before niches
  included). A repost of it gets a card of its own. — Folded into it, the
  repost would be counted and reach nobody either, which is a post lost.
- **Review: a queued card whose post its reader's settings no longer match
  is skipped when its turn comes** (`match.wants` again, counted
  `delivery:skipped`), like one for a reader who paused. — The card was owed
  to the settings they had; the settings they have now are what they asked
  for.
- **Review: the old subscribers' invitation goes through the outbox** at
  bulk priority, queued in the transaction that marks them invited; whoever
  has set up by their turn is skipped. — At Telegram's pace, after the cards,
  counted and tried again like any message for many users, and still at most
  once.
- **Review: a broadcast's report that Telegram did not take is tried again a
  minute later** (`REPORT_AGAIN`), and the outbox goes on meanwhile. — A
  network blip must neither lose the report nor stop the cards.
- **Review: a stop is graceful** — SIGTERM or SIGINT stops taking rows and
  gives the messages in the air 10 seconds (`STOP_GRACE`) to come back and be
  recorded; systemd waits 30 (`TimeoutStopSec`). — A deploy otherwise sent
  every card in the air a second time. The window left is a process killed
  harder than that, a few cards at most.
- **Review: churn is counted when a flag changes** — `user:paused`,
  `user:stopped`, `user:resumed` (once for a /resume that undid both),
  `user:unreachable` — and `/stats` and the recap show the period's under
  «За период». — The states now say who is gone; the moves say how fast.
- **Review: `SUPPORT_CONTACT` is optional**, and `/help` names whom to write
  to only when it is set. — No placeholder contact in front of users.
  *Superseded below: the support team is always named.*
- **Review: whatever is written in the DM that no command takes is
  answered**: before setup with the greeting and the setup (the user record
  made, as `/settings` makes it), after with «Я не читаю сообщения…»; a group
  and a banned user get nothing. — Silence reads as a broken bot.
- **Review: every part of `/settings` ends with a plain «Готово»**, not only
  the last niche screen; the summary keeps «✅ Готово». — On those screens ✅
  marks what is chosen, and a «✅ Готово» under «✅ Заказы» read as one more
  choice. A part of one screen has no «Назад», which led to the same place.
- **Review: a card is named LinkedIn by its feed's key** (`mail:li`,
  `mail:li:<alert>`), and an HN feed's «HN · » is dropped after the
  platform's own name (`TITLE_PREFIXES`). — The feeds' titles are the
  reports' and stay as they are there.
- **Review: «📨 Отписал» goes beside «🔗 Открыть пост» when each label fits
  half a phone's row** (16 characters, `HALF_ROW`); on an admin's card with
  «Блок» the two marks keep a row of their own. — Three buttons to a row cut
  the labels short.
- **Review: «Блок» on a card older than the orders are kept says to use
  `/block`**, in the words «Отписал» gets there. — The admin still has a way.
- **Review: `/start` after `/stop` says «С возвращением! Лента снова
  включена.» only when it is**; a pause from before `/stop` still holds (M3),
  and then it says «С возвращением!» and the menu says paused.
- **Review: a hybrid vacancy is 🔀**, the office's 🏢 and remote's 🏠 kept;
  a card with no title is «Заказ» or «Вакансия» by its section. — Told apart
  at a glance.

## Decided by the owner after the review

- **A post is never let through without a niche of the catalog** (the owner,
  2026-11-17: "the niche must be mandatory"). Stage 2's answer that lets a
  post through but names no niche the catalog has — the key left out, or
  only keys it does not have — is not taken: the next model of the chain is
  asked, as for an answer with no JSON, and if none names one the post is set
  aside and tried again like any post with no verdict, and counted
  `unparsed` once it keeps failing. Work outside the niches is turned away as
  `not_niche`, which the prompt now says outright. `no_niche` stays only as a
  guard that should read zero, logged as an error if it does not. — A post
  with no niche reaches nobody, so letting it through only hid it; asking
  again costs a call, and only on the posts a model got wrong.
  (Changed by the pre-launch review, R05-009: the rule stands, but when every
  try of the chain answers with no niche, the post is turned away as
  `no_niche` and counted `rej:no_niche`, rather than set aside and asked again
  every six hours for a week — about ninety billed calls to the same answer.)

## Taken while testing the branch on real models

- **A title-only order is tier A without a quote** (`llm.tier`, given
  `Post.title_only`), as a vacancy is. — The M2 decision kept a LinkedIn
  listing whose title says contract or freelance as an order's card, but the
  prompt rules a bare role out as a quote and such a listing has nothing
  else, so every real model left it in tier B, which since M4 reaches nobody:
  both listings of the kind in `evals/hard_cases.jsonl` were lost that way.
- **A job board's post of one opening is that opening, not an ad** (`ad` in
  stage 2's prompt), whatever line of the board's own it ends with. — Boards
  such as r/remotearmy post each vacancy with its employer, its salary and a
  link to apply, and close with «Register for free at … for more remote
  opportunities». minimax-m3.1-flash, second in the production chain, read
  that closing line as the post and turned away 51 of the 61 such posts of a
  week it was given; nemotron-3.5-super let 39 of its 40 through. The board's
  line sells the reader nothing, and the opening is what a freelancer looking
  for work would want.

## Taken while adding the job boards

The owner asked on 2026-11-18 for five boards to be read, RSS allowed:
Remote OK, Hashtag Web3, web3.career, CryptoJobsList and Remotive. How they are
read was decided here; see [boards.md](../boards.md).

- **Every board is on by default, web3.career with them, read once its API
  key is set** (`WEB3CAREER_TOKEN`). — It has no feed without the key: both its
  JSON and its RSS take one, free from web3.career/web3-jobs-api. A key missing
  skips that board and says so in `/list` and `/status`; it does not stop the
  bot from starting, which would take every other source down with it.
- **Remotive is read through its RSS feed, four times a day at most.** — Its
  feed's and API's terms invite sharing with a link back and the board named,
  which the card does; its general terms forbid reposting listings to
  "messaging groups", scraping or "automated means" without written
  permission, and commercial use, and the API's call "displaying our jobs in
  order to collect signups" a breach — the bot asks for `/start`. Read on the
  reading that the published feed and its terms are that permission, as the
  owner's "the first five, RSS freely"; it is the owner's call to make again
  before the bot charges for anything, and dropping `remotive` from `BOARDS`
  undoes it.
- **A board's first read hands over its last three days; an undated listing
  then, and an older one, is skipped** (`before_added`). — A dated listing is
  new or not by its date, like a subreddit post; CryptoJobsList dates none,
  and its feed of 100 could be a month deep. A listing older than that on a
  later read is `before_added` too when it went up before the first read — the
  board dropped a newer one and it moved up — and `too_old`, a loss, counted
  and alerted, when it went up since.
- **A board's last read, its failures and their alerts are written down.** —
  Every push to `main` is a restart: in memory, Remotive would be read once
  more by each deploy, and a refused key alerted again by each.
- **A board that turns over whole between two reads is alerted as a gap.** —
  Hashtag Web3's hundred listings are a day and a bit; an outage longer than
  that loses what scrolled past, and nobody can ask the board for it.
- **A listing's author is its employer**, so «Блок» blocks a company on every
  board (`boards:<company>`). — The boards have no posters of their own; the
  spam a block is for is an agency flooding them.
- **A listing with no description is a title-only post** and becomes a short
  vacancy card with the link, as a LinkedIn alert's role does. — Hashtag Web3
  gives only the fields for one listing in twenty.
- **Remote OK's closing paragraph is cut from every listing.** — Its tag is
  the reader's IP address in base64: this server's address, on every card.
- **No pre-filter by the board's category before the models.** — Stage 1 is
  cheap and reads the role in the first line; a board's categories («Web3 /
  Crypto», «1510 Global Business Services») say little a filter could trust.
  If the boards' share of stage-1 calls hurts, this is the lever.

## After the product: metrics, vacancy filters and the UX pass

Asked for by the owner on 2026-11-19 as one plan — statistics for everyone
and for each user, the orders' filters for vacancies, a full UX test — and
approved as written; what the plan left open was decided as it recommended.

- **Vacancies have the orders' filters: a lowest salary and «без зарплаты»**
  (`min_salary_usd`, `show_no_salary`), settings of their own beside the
  budget's. — A user of both sections wants $300 orders and $3 000 jobs; one
  number could not say both.
- **The salary thresholds are $500, $1 000, $2 000, $3 000 and $5 000 a
  month** (`users.SALARIES`). — Chosen without a look at production, which a
  session has no reach to: `budget_usd` of a vacancy is already a month of
  it. To be checked against what vacancies really pay; a threshold is a line.
- **A vacancy with no salary is shown unless the user says otherwise, and the
  screen says what hiding them costs** («Из LinkedIn почти все такие»). — A
  LinkedIn listing is a title, a company and a place; a default that hid them
  would empty the section.
- **Work format is a filter too** (`exclude_formats`), though orders have no
  such thing. — The fact was already read out of every vacancy, and an office
  job in another city is the plainest noise in a freelancer's feed. Stored as
  what is left out, like the countries, so a format the facts gain later is
  taken by everyone; a vacancy that names none passes; the last format cannot
  be tapped off, since none at all is the section turned off. *The screen
  was redrawn by the UX pass below; what is stored did not change.*
- **Each is a screen of its own in the setup**, «Зарплата» and «Формат
  работы», after the budget and only with vacancies on, and a part of its own
  in `/settings`. — One question a screen; the setup is two taps longer for
  those who take vacancies, each answered already by its default.
  *Reversed by the UX pass below: the filters left the setup.*
- **Users set up before this keep their feed as it was**: the new settings
  default to any salary, shown without one, every format. No migration: the
  settings are one JSON column.
- **`/me` is a screen of the settings**, drawn in place: «⚙️ Настройки» under
  the numbers, «📊 Статистика» in the menu. — It was a command and nothing
  led to it or from it; a user who sees «бюджет скрыл 20» is one tap from
  the budget.
- **`/me` says today and «За всё время» in a line each, and breaks down the
  week and the month**; a range that repeats the one before it is left out.
  — Four full blocks were a screen of numbers nobody reads; a new user's
  month is their week.
- **The share marked is said beside the marks**, and each section carries its
  own marks. — The vision's "share of cards marked" was the owner's number
  only; it is the one a freelancer judges their week by.
- **Cards are counted by where they came from** (`cards:src:<place>`):
  Telegram, Reddit, Hacker News, the job boards, LinkedIn, «Форумы». The bot names the place
  (`telegram._place`) and `match.counted` only files it, since nothing in
  `core/` names a source. Counted from the day it shipped; nothing is
  back-filled, because `deliveries` is pruned with the orders.
- **What a user's filters kept from them is counted when they ask**, off the
  week of orders still on disk (`account.own_numbers`), never per post per
  user. — Matching costs no writes today whether ten users get a post or a
  thousand; a counter per filter per user per post would end that for a
  number looked at now and then. The price is that it reaches back only as
  far as the orders are kept, which is the week it speaks of.
- **The setup funnel keeps one number a user, the furthest step they saw**
  (`users.reached`, an index of `users.STEPS`), not a counter a step a day.
  — "Of those who came this week, how many got to the niches" is a question
  about users, and a counter cannot say which of its taps were the same
  person going back and forth. The filters are one step: which of them a
  user is asked depends on their sections, and four steps some never see
  would read as four drops. *No step at all since the UX pass below.*
- **Users from before the funnel read «/start N → готово M»**: one who has
  set up counts as through every step, and one who has not as having pressed
  /start only. — Nothing was written down of where they stopped.
- **The speed of the feed is counted per card delivered, by place, in
  buckets** (`lag:<place>:<bucket>`), from the post's own time. — "Сразу, как
  появляются" is the greeting's promise and nothing measured it. Per card,
  not per order, so the queue behind a post that matches five hundred is in
  the number; in buckets, because a daily counter can be summed over any
  period and a percentile cannot; by place, because Reddit's archive and
  LinkedIn's digest are slower by nature and would hide Telegram slowing
  down.
- **A quiet feed is one that is on, was on before the window began, and
  brought nothing in it**, the window never shorter than seven days. — A
  user who came yesterday has not had a week, and a day without a card is a
  slow day. No message is sent to a quiet user: the owner sees who they are
  (`/users тихие`) and what their filters kept back (`/user`), and decides.
  *Exactly seven days since the UX pass below.*
- **Fifty cards a day is "flooded"** (`FLOOD_PER_DAY`), counted and shown
  only when someone was, with nothing held back at it. — A number to look at
  before any digest or daily cap is designed; picked by eye, to be moved once
  production says what a day looks like.
- **Retention is by the week of joining, and "still there" is a card or a
  tap on days 8–14 and 29–35**, beside who gets cards now. — The flags say
  who has not left; the second week and the fifth say who came back, which a
  user who muted the chat and never paused would otherwise pass for. *A card
  is no return since the UX pass below.*
- **Only the users' own commands are counted** (`cmd:<name>`). — Whether
  anyone opens `/me` or `/help` is the question; the admins' commands are a
  handful of people, and free text is not a command.
- **Global numbers stay with the admins.** A user sees their own in `/me`
  and nothing of anyone else's.

## The UX pass: what the audits changed

The last stage of the same plan. Every screen was walked through the real
dispatcher (`tests/test_ux.py`, written out by `scripts/screens.py`) and the
transcript read by five reviewers who had not written it — a new user, a
returning one going through every command and state, a reader of cards, the
owner reading the reports, a copy editor. What they found was fixed, and the
rules behind the fixes became checks over the walk. What reverses a decision
above says so; what was left to the owner is at the end.

**Setup and settings**

- **The filters are no questions of the setup.** Three questions — sections,
  niches, sub-niches — and the summary, where each filter is a button and
  already answered by its default. Reverses "each is a screen of its own in
  the setup" above. — The longest path was eleven screens before the first
  card and the shortest nine taps; a filter's default is "everything", so
  the question was a tap to confirm what already held. It is seven taps now,
  and the heading counts «Шаг N из 3» whatever is chosen: the total used to
  change under the finger with every section tapped.
- **The work format is chosen like a sub-niche**: «Любой формат» until one
  is tapped, then only the ones marked; taking the last off is any again. —
  It was the one screen where every mark was on and a tap took away, ending
  in a refusal («Оставь хотя бы один формат»). Stored as before, as what is
  left out.
- **Two buttons that say what they do, «Без бюджета — присылать» and «… не
  присылать»**, in place of a second question answered «Показывать» or «Не
  показывать». — Under six thresholds nobody could tell what the two words
  were about.
- **Turning a section on or off says which filters came or left**, and a
  set-up user's last section or niche is refused with what to do instead. —
  The menu a user came back to was not the one they left, with no word why.
- **A user who left the setup comes back to its summary**, under «Продолжим:
  твой выбор сохранён», once the three questions are answered.

**The feed's state**

- **Whether the feed is on is said first, in the same words on every
  screen, and a stop wins over a pause**: the menu's second line, `/me`, the
  answer to free text. — A user who had paused and forgotten wrote «почему
  ничего не приходит?» and was told the bot reads no messages.
- **`/pause` holds the cards and nothing else; `/stop` holds everything, the
  bot's news included** — said in each command's answer, in the menu and in
  `/help`. `/pause` under `/stop` is refused.
- **`/start` after `/stop` still leaves a pause from before in place** — the
  owner's decision above, kept. What changed is that it is said: «Лента пока
  на паузе», with the button that turns it on. `/resume` and that button
  undo both.
- **No answer is a dead end**: «⚙️ Настройки» under every answer to a set-up
  user, «▶️ Включить ленту» above it when the feed is off, «🚀 Настроить
  ленту» for whoever has no feed.
- **A banned user is told whom to write to** (`SUPPORT_CONTACT`) in the DM,
  and a tap gets a window instead of a line that is gone in a second.

**The card**

- **Title, then the section and the pay in one line, then the niches.** —
  "How much" is what a card is opened for, and it was the fourth line.
- **A rate says the month the filters compared** («$20/час (≈ $3 200/мес)»),
  as another currency says its dollars. — A $20 order passing a $1 000
  threshold looked like a filter that does not work.
- **A salary is 💵 and a budget 💰 everywhere**: on the card, on the filter's
  button, in the summary, in `/me`.
- **The time names its zone** («МСК», or an offset for any other
  `RECAP_TZ`).
- **«Открыть пост» opens the copy anybody can open**, the other copies are
  named by where they lead — three, and a count of the rest — and a card
  whose only link is into a closed chat says so. — The copies were numbered
  1 to 10, and a button into a private chat opened nothing with no word why.
- **A title is cut at 70 characters, at a word.**

**Numbers**

- **A percent is «11%», and is said only of twenty or more** (`MIN_BASE`,
  `ME_SHARE_FROM`), in `/me` and in the owner's reports alike; under that,
  the count. — With five users «33%» is one person's week. Twenty is picked
  by eye, like `FLOOD_PER_DAY`.
- **No "active" users in the owner's reports**: "was sent a card" and "came
  themselves" are two numbers. — Their sum called everyone the bot wrote to
  active.
- **Retention is by calendar week, and coming back is writing or tapping.**
  Replaces "a card or a tap" above. — A card arriving counted as a return,
  so everyone whose feed was on had come back; and a week of "the last seven
  days" moved users between rows from one reading to the next. A tap on a
  card's link the bot cannot see, and the report says so.
- **A quiet feed is counted over the last seven days whatever the report's
  period**, so the number in a report is the list `/users тихие` names.
- **The setup's line reads «закончили N из M · остановились на шаге: …»**,
  the stops adding up to those who did not finish. — The chain of arrows was
  cumulative and read as losses at the wrong step.
- **`/user` says «последний шаг», never «бросил(а)»**: the user may be on
  that screen now. No «(а)» anywhere: a sentence is built so it needs no
  gender.
- **A line of `/users` carries `/user_<id>`**: a user is opened by a tap,
  not by an id retyped.

**Words**

- **One vocabulary** (`tests/test_ux.py`, `NEVER`): what arrives is a
  «карточка», what it is about a «заказ» or a «вакансия», never an
  «объявление»; the bot «присылает»; «как только», not «сразу, как»; «$1
  000», the sign first and the thousands apart; a toast is one line without
  a full stop.
- **The button is still «Отписал»**, and its count in `/me` is «Отклики».

**The second reading**

After the fixes a reviewer who had seen none of the audits read the whole
transcript again, as a user and as the owner. What that changed:

- **A threshold says what it does to a post with no money in it**, on the
  summary too: «от $300, только если указан» beside «от $300 или не
  указан». — The bare «от $300» read as the looser of the two.
- **Taking off a niche narrowed to some sub-niches says the choice is
  gone.** — Put back, the niche starts whole, and the screen shows only a
  mark missing.
- **`/pause` says that what is found meanwhile does not come afterwards.**
  — «На паузе» reads as a queue held back; it is not one, and `/resume`
  now promises «новые» cards for the same reason.
- **Free text is answered with the feed's state first, on or off.** — «А
  где заказы?» is what people write to a bot that is silent.
- **A vacancy's salary in another currency says «/мес» with its dollars**,
  as a rate does: it is a month the salary filter compared.
- **A closed chat the bot reads is named by its title** among a post's
  other copies, not «закрытый чат» three times over.
- **The owner's reports mark a feed that is on with 🟢, as the user's menu
  does**, and call the per-reader numbers «у каждого из получавших» when
  they are a list of people rather than a median.
- **`/stop` stands beside `/pause` and `/resume` in the command menu**, and
  `/help` is last.

**Left to the owner**

- **«Отписал» should be renamed, and two readers said so independently**:
  the copy editor (slang, masculine) and the second reader (it is one
  letter from «отписался», "unsubscribed", on a button under a card). It
  is the product's word since the team's feed, in every doc and in the
  owner's reports, so a pass about screens did not change it; «Откликнулся»
  would match «Отклики», which `/me` already calls its count.
- `MIN_BASE`, `FLOOD_PER_DAY`, the salary thresholds and the title's 70
  characters were all picked without production data.
- **Nothing here was seen on a phone.** The walk is the bot's real
  dispatcher with Telegram faked: widths are counted in characters, a
  private chat's link was not tapped, and the rich messages were not
  rendered. A pass on iOS, Android and Desktop needs a staging bot's token.

## Switching sources off: the team's and each user's

- **An admin switches a whole platform off from the bot** (`/off reddit`,
  `/on reddit`), kept in the database, not in `SOURCES`. — Stopping a
  platform that misbehaves used to take an edit of the environment and a
  deploy; a switch kept in memory would be undone by the next restart. The
  run is cancelled, not crashed: nothing is counted or alerted, and
  `/status` says it above everything else, so a platform switched off and
  forgotten does not pass for a quiet week.
- **Each user leaves out the places they do not want cards from**
  (`exclude_places`): Telegram, Reddit, Hacker News, the job boards,
  LinkedIn, the forums. — The same six the user's own numbers already file
  cards under (`cards:src:<place>`), so what `/me` counts by place is what
  can be left out. LinkedIn is apart from the forums though both come by
  mail: a user who wants no vacancies from LinkedIn may still want the
  forums' orders. Stored as what is left out, like the countries, so a
  platform added later reaches everyone.
- **The last place cannot be left out**, as the last section or niche
  cannot: no place at all is the feed turned off, which its own switch says.
- **Only the places this host reads are offered, and a user who keeps none
  of them is held to none.** — A button for a platform not read changes
  nothing, LinkedIn included when the mailbox leaves its alerts unread; and
  a choice made while more were read must not, after `SOURCES` shrinks to
  what the user left out, quietly end their feed. With one place there is
  no screen at all. A platform switched off with `/off` is still offered:
  it is meant to come back.
- **A post comes from every place its copies did.** — Reposts are folded
  into the first copy, and a user who left out where that one came from
  would otherwise never see a post reposted where they read. The repost's
  source is kept on the order (`also_from`), and the bot queues the card
  for the users only that place lets through; nobody gets it twice.

## Support

- **`/support` and «🛟 Поддержка» in `/settings` name the team by name**,
  @x0Naezo and @unwinned unless `SUPPORT_CONTACT` names others, with a
  button that opens each one's chat. — A question had nowhere to go but a
  line at the end of `/help`, shown only when the setting was filled in;
  free text in the DM now points to `/support` as well.
- **The screen says these are the only accounts and that they never ask for
  money, passwords, codes or access.** — A free bot with a public username
  is what scammers pose as; saying what the real team never does is what
  lets a user tell them apart. Since plans are sold, it says that payment is
  only the invoice `/tariff` makes and that the team never asks for money
  in a private message (review R09-001).
- **`SUPPORT_CONTACT` takes Telegram usernames only.** — Each becomes a
  link button, and an e-mail address or a typo would be a dead one; what is
  not a username is left out, and with none left the team's own are named.

## A person's data erased on request

The pre-launch review found nothing could erase a user (R12-004). Whether
users erase themselves and how long data is kept are the owner's questions;
this much does not depend on them.

- **An admin's `/forget <id|@username>` erases one person, after a
  confirmation that says what goes and what stays.** No user-facing command
  and no retention yet. — A request comes through support either way; the
  owner decides on self-service. Change: a user's command calling
  `store.forget`.
- **Payments stay, under the id, without the link to the provider's page;
  an open invoice is closed `expired`.** — The accounts need the sums; an
  expired invoice is still read for two days, so one paid after all reaches
  the admins. Change: `store.forget`.
- **A banned person keeps a bare row: the id, the ban and the flags.** —
  With no row, their next `/start` makes a new user with a new trial.
- **A Team group whose feed runs stops the erasure of its owner**, with the
  `/plan <chat id> free` that ends it; a group that no longer runs, or was
  never added, goes with them. A member's «Беру» is let go. — Other people
  read a running group; an ended one is the owner's alone. Change:
  `store.running_groups`.
- **The counters of `/stats` keep the erased person's part**; what is read
  from `users` and `user_days` loses them, past days included. — A count
  names nobody. Change: undo their marks with `store.mark` instead.
- **An admin is not erased.** — Their rows are the team's work: blocks,
  broadcasts, sources switched off.

## Plans and paying for them

The owner set the plans, the prices, the trial and Free's limits on
2026-11-20; what follows is how the rest was decided.

- **A profile is one section and one niche, with its own filters.** — The
  owner's examples ("orders in code only", "work in video editing only";
  Pro as "two lines of work and three of orders") are each one of both, and
  five such profiles are what Pro's limit counts. Sections and niches are
  picked with one tap on every screen now. A profile kept from before has
  both sections and every niche it had, and works as it did; a tap on one
  of its marks takes that one off, as it did before. Change: let a
  profile hold several niches again in `users.set_niche` and the niche
  screen.
- **Past the plan's profiles, the oldest are matched and the rest kept.** —
  A Pro user who drops to Plus loses no setup, and the screens say which
  profiles are not active. Change: a choice of which one stays active.
- **The trial starts at the first «Готово»,** not at `/start`, and never
  twice. — Five days of a feed that is not set up are five days lost. Users
  set up before plans existed — the team — get no trial and need `/plan`.
- **Free's cards wait in the outbox with a `not_before`; past three a day
  they are not queued.** — Nothing about the order changes, and a payment
  lifts both at once by moving the held cards to now. The first card over
  the cap queues one line a day that says so. Change: `users.PLANS`.
- **A payment carries over what is left of the plan running**, at the ratio
  of the monthly prices for another plan, so an upgrade mid-term loses
  nothing; a plan cheaper than the one running is not sold. Change:
  `users.extend` and `account.offered`.
- **The provider is polled every 30 seconds, not called back.** — The bot
  has no public address; a webhook would need one. An open invoice is one
  request a pass. Change: a webhook once the bot sits behind HTTPS.
- **Without a provider, users are told payment comes soon and admins get a
  test invoice** that settles down the real path. — The flow can be tried
  end to end before there are Heleket keys; nobody can pay for nothing.
- **Money that moved with no plan of it is the admins'**: an underpayment,
  a refund, a hold, an invoice open for two days — closed and alerted by
  number, sorted out with `/plan`. No automatic partial credit.
- **Plans are sold in Telegram Stars first, crypto under them.** — Telegram's
  terms ask bots to sell digital goods for Stars, which a buyer pays in the
  app, by card too, where crypto takes an exchange; Stars need no key and
  no polling, since Telegram asks the bot before it takes them. A price in
  Stars is the dollars times `STARS_PER_USD`, so the two stay one price.
  Change: `STARS_PER_USD`, or 0 for crypto alone.
- **Stars that can buy no plan go back by themselves** — a second payment
  of an invoice, a payer banned since Telegram was told yes. — Unlike
  crypto, a refund in Stars is one call and certain; whatever Telegram will
  not take back is the admins', with `/refund`. A refund leaves the plan as
  it is: what it was before cannot be told from what it is now.
- **The old `users.settings` column is left in place** after it is moved
  into a first profile. — A rollback of the code alone then still finds
  every user's settings; nothing reads the column now.
- **/me and /user name no threshold when several profiles are matched.** —
  The reason a post was kept back is some profile's, and naming the first
  profile's budget would be wrong as often as right.
- **One reminder, a day before the end.** — Change: `billing.REMIND`, or a
  second one in `billing.check`.

## Team: a feed into a group

The owner decided on 2026-11-20: a Team plan of up to five profiles,
everything Pro has, cards at once and with no limit, into a Telegram group;
one person — the group's owner — pays, per group; «Беру» on a group's card,
the first tap takes it, the card says who to everyone, the others are told
who, and the one who took it can let it go. What follows was decided
without the owner, the questions asked first answered by the defaults the
task gave.

**The questions, and the defaults taken:**

- **The price is $49 a month, $129 for three, $490 for twelve, per group.**
  — Change: `users.PRICES`.
- **No trial.** — A group is bought by someone who already knows the feed
  from their own DM. Change: a `team` trial in `store.pay`, as
  `finish_setup` gives Plus.
- **The group's owner and its admins set its feed up**, the admins checked
  with Telegram's `getChatMember` at every tap. — A team lead who is an
  admin should not have to ask the payer for every niche; asking at the tap
  means an admin who stepped down can no longer. Change:
  `account.may_edit` — the owner alone is one line.
- **As many groups per owner as are paid for, each on its own term.** — A
  studio with two teams buys two. Change: a cap in `billing.on_team`.
- **Only the one who took a card can let it go.** — Anyone else letting it
  go would undo a colleague's claim behind their back. Change:
  `store.take`.
- **No forum topics:** a group with topics gets its cards in the general
  one. — Postponed: it needs a thread id on every send and a screen to pick
  the topic. Change: a `thread_id` on `groups` and `_post_to`.

**How it was built:**

- **A table of groups, not groups as rows of `users`.** The two compared:

  | | `groups` table (taken) | rows of `users` with a negative id |
  |---|---|---|
  | Matching, the outbox, the screens | take a `users.User` either way: `store._group` makes one with `group` and `owner` set | take the row as it is |
  | What a group has that a person has not | an owner, a one-time token, a title, `present` / `can_post`, a row before the bot is in the chat (no chat id yet) | columns of `users` that mean nothing for a person, and a placeholder id until the bot is added |
  | What a person has that a group has not | nothing to ignore | setup steps, pause, stop, ban, trial, `/me`, the funnel, the cohorts — every one of them would have to skip groups |
  | Every count of users (`/users`, `/stats`, the recap, a broadcast) | untouched | each needs `user_id > 0`, and a forgotten one counts groups as people or broadcasts into them |
  | A plan's end, a payment | `_PLAN_ROWS` picks the table — one more branch | the same code as a person's |

  The second is shorter for the plan's end and wrong in every place that
  counts people; a group is not a person who stopped or paused. What both
  share — the profiles, the outbox, the deliveries, a reader's own numbers
  — is keyed by chat id, which keeps the two apart by its sign. Change: a
  migration of `groups` into `users`, and `user_id > 0` wherever people are
  counted.
- **A group's first profile is a copy of its owner's first**, made when the
  bot is added. — The feed starts at once, and the owner changes it from
  their DM; an empty group would have nothing to show for the first hour.
- **«Беру» is counted in the group's own numbers** (`user_days` under its
  chat id, `took`), not its owner's. — Whoever pressed it, it is the group's
  card; the owner's numbers are what they read themselves. Let go, it is
  taken off the day it was taken, so the count is the cards taken and held.
  Change: `store.take`.
- **The people's numbers read `user_id > 0` only**, and the groups' are a
  line of their own in `/users` and `/stats`. — A group's hundred cards a
  day would make the median user look flooded.
- **A group has no pause, `/me` or «Мои группы» of its own**; its feed is
  turned off by the bot being removed, or by Team ending. — Nobody asked
  for one, and every one of them is a screen to keep. Change: `_PERSON_ONLY`
  in `account.py`.
- **Being added without a link, the bot says how in the group after
  `GREET_AFTER` (5 s)**, unless the link's own `/start` bound it meanwhile.
  — Telegram tells of the bot being added before the link's `/start` comes;
  answering at once would tell a group that is binding to go and pay.
- **A group's chat is sent no faster than one message in three seconds**
  (`outbox.PER_GROUP`). — Telegram's limit in a group is about twenty a
  minute; the outbox's one a second would be throttled in any busy group.
- **A group the bot was removed from is marked at the first refusal**, as a
  person who blocked the bot is, and its queue dropped; the owner is told
  in the DM, never alerted to the admins. A group made a supergroup moves
  in one transaction everywhere its chat id is kept.
- **`/plan` gives a group's plan to a group only**, by its chat id, and a
  person's to a person; the default plan to either. — Team on a person
  would send their cards nowhere; Pro on a group would be its owner's
  money on the wrong row.
- **Paying for a group is its owner's alone.** — A group's admin may change
  its feed, not spend on it; the invoice is the payer's own, as any other.
- **«Взял: <имя>» is kept as the owner worded it**, though it reads as
  masculine; the toasts around it («Карточка твоя», «Уже взяли: <имя>»)
  are worded with no gender, and say «карточка», since a group's card may
  be a vacancy (review R09-013). Change: `texts.taken_line`,
  `texts.taken_button`.
- **A link used in the chat of a group whose Team ended renews that
  group**, rather than making a second one for the same chat. — The chat
  keeps its profile, its numbers and the «Беру» on its cards; two groups on
  one chat would split them. In the chat of a group still on Team it binds
  nothing. Change: `store.group_bind`.
- **Rights given back to a whole group are read from `/settings` in it.**
  — Telegram sends no `my_chat_member` when a group's own permissions
  change, only the bot's, so a group muted that way would stay marked
  muted for good; the owner's notice asks for `/settings` there, and the
  bot answering in it is the proof. Change: `groups._wrote`.
- **A group's "retry after" holds that group's chat alone.** — A busy group
  throttled by Telegram is its own limit, not the bot's; holding everyone
  for it would slow every DM. Change: `outbox.Sender`'s 429 branch.
- **«Отписал» tapped in a group is refused.** — A group's card has «Беру»
  instead; a mark redrawn on it would turn the card everyone reads into
  one person's. Change: `telegram.cb_pitch`.

## The owner's request of 2026-12-15: the card in English, a niche for 3D

- **Stage 2 writes the card's words in both languages in the one answer**
  (`title_en`, `description_en`, `red_flags_en`, `budget_en` beside the
  Russian), rather than a second call that translates for readers in
  English. — One reading of a post serves every reader, and a call per post
  and language would double the calls for a share of the readers; the price
  is about a third more of stage 2's output tokens. Change: `PARSE_PROMPT`
  and `llm.WRITTEN`.
- **An order stored before keeps its Russian for a reader in English**; none
  is read again to get its English. — A card is read the day it comes, and
  a second call for each stored order buys nothing a reader sees. Change:
  `telegram._in_language`.
- **3D graphics is a niche of its own** (`three_d`, «🧊 3D-графика»), after
  Video, with four sub-niches: modelling and assets, renders and
  visualization, 3D animation, 3D printing and CAD. — Renders made in
  Blender reached the developers, and no sub-niche fit a still render or a
  model; the prompts now say a niche is what is handed over, not the tool.
  3D printing and CAD is the owner's to keep or drop: it is a model to make,
  but CAD is closer to engineering. Change: `niches.CATALOG`.
- **The key is `three_d`, and a model's "3d" is read as it.** — A key starts
  with a letter (`test_the_catalog_is_the_visions_table`), and a model shown
  "3D graphics" writes "3d"; dropped, it would cost the post its niche.
  Change: `niches._SPELLED`.
- **Video's «3D и анимация» is «Анимация» now, under the same key, and 3D
  animation is filed under it as well as under 3D's «3D-анимация», by the
  code** (`niches.ALSO`), not only by the prompt as Web3 development is. —
  The video readers who picked it before keep getting 3D animation without
  touching their settings; a still render or a model goes to 3D alone, and
  nobody is told: the owner can `/broadcast` that 3D has a niche now.
- **Evals can say where a post must not go** (`not_in`). — A render filed
  under 3D and development at once counted as filed right, though it reached
  every developer; such a card is now filed wrong and listed apart.

## Reddit through a paid API (2026-12-22)

- **Monid, by the call, in place of the free archive**, which has had no new
  posts since 2026-12-17. — Asked for by the owner. The archive's reader stays
  in the code, switched off by `REDDIT_PROVIDER`, not removed.
- **Subreddits are read at three paces, not all alike.** — One call reads one
  subreddit (several in one are refused, measured), so the pace is the price:
  20 every twenty minutes, 80 every two hours and the rest every six, $0.90 a
  day for 250. The owner took these over twice as fast for twice the price
  (2026-12-23): an order comes up to twenty minutes late from a subreddit that
  matters and hours late from a quiet one. Who is fast is decided by the orders
  of the last 30 days and by `REDDIT_PRIORITY`. Change: `poller.TIERS`.
- **The first read of a subreddit delivers nothing**, on the day of the switch
  too. — What was written while the archive stood still is told as a loss, in
  one message, rather than sent as a burst of orders days old.
- **At the day's budget the priority subreddits go on, at 120% nothing does.**
  — A runaway day is capped at $2.40; the price of a call is never accepted
  higher by the code. Change: `DAILY_BUDGET_USD`, `monid.MAX_COST`.

## Finer sub-niches, and Reddit on Pro and Team (2026-12-24)

- **Sixty-three sub-niches in place of thirty-one**: games, QA, security,
  desktop, embedded, 1C and ERP, online stores and more in Development, and the
  same kind of split in the other four. — Asked for by the owner. A game or a
  test job named no sub-niche before and went to every developer. Change:
  `niches.CATALOG`.
- **A profile narrowed to an old sub-niche gets what was cut out of it, once.**
  — Whoever picked sites on CMS had Shopify stores in it. Entirely new
  sub-niches are added to nobody. Change: `niches.SPLIT`, `store._split_subs`.
- **Reddit's posts go to Pro and Team only**, not to Free, Plus or the trial. —
  Asked for by the owner: it is the one source paid by the call. Change:
  `closed` in `users.PLANS`.
- **A post seen on Reddit and somewhere else still reaches everybody.** — What
  is closed is the place, not the order; it costs nothing to read elsewhere.
- **The bot says what is behind the plan**, in the greeting, the plans, the
  sources and `/me`, and sends no message about it. — A user finds it where
  they look at their feed; nobody is written to about a plan. The owner can
  `/broadcast` it.

## Promo codes (2026-12-24)

- **A code takes a percent off one purchase of any plan, for a set number of
  people and until a set minute.** — Asked for by the owner, for Christmas
  first. Change: `/promo`, no deploy.
- **It is sent to the bot as a message, or typed after «🎁 Ввести промокод» on
  the screens that sell.** — The word is all a post about it has to say, and
  whoever is about to pay looks for where to put it (the button, asked for by
  the owner the same day). No button while no code runs: it would send people
  looking for one.
- **A place is taken by a payment or an open invoice, not by typing the word.**
  — Counted at the typing, a hundred curious people would end a code nobody
  bought with. Change: `store.promo_codes`.
- **One purchase each, of any plan and any term.** — Asked for by the owner as
  "any plan"; a year at half price is the most a code can give away.

## A plan for a week (2026-12-24)

- **Every plan is sold for a week too: Plus $3.50, Pro $7, Team $17.** — Asked
  for by the owner, so that people can try the dearer plans; the price is a week
  and a half of the plan's month, so the month stays the better buy. Change:
  `users.PRICES`.

## LinkedIn is vacancies only (2026-12-25)

- **Every LinkedIn listing is a vacancy, a contract or freelance title too.** —
  Asked for by the owner: there are no orders on LinkedIn, and a contract there
  is a job for months that an employer or its agency fills. This replaces M2's
  "a title-only contract is still an order's card" for LinkedIn; on a job board
  it still holds. Whoever takes only orders gets nothing from LinkedIn now.
  Change: `vacancy=` in `sources/mail/linkedin.py` and the job-alert lines of
  stage 2's prompt.

## A role with no result and no term is a vacancy (2026-12-25)

- **An order has an end: a result, a number of pieces or a stated term. A role
  with none of them is a vacancy, also when the post says "freelance",
  "contract" or "remote".** — Asked for by the owner after "Freelance Data
  Engineer (Fresher), ₹15,000–20,000 per month" came as an order. Stage 2's
  prompt used to call any contract, freelance or monthly-paid work an order,
  and an order when unsure; on Reddit those words stand in vacancies just as
  often. A contract for three months or eight videos a month stay orders, paid
  monthly or not. Change: QUALIFIES in `llm.PARSE_PROMPT`.
