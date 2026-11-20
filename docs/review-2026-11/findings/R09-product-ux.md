# R09 — Product, UX and the bot's copy (RU/EN)

Scope covered: both full screen walks (`scripts/screens.py`, RU and EN, 140
screens each), plus a scratch render of every text the walk does not reach
(invoice, Team, group notices, plan reminders, the daily cap:
`scratchpad/r09/notices.py`); `delivery/texts.py` and `texts_en.py` whole;
`delivery/account.py` (screens, commands, the gate, language guess);
`delivery/billing.py` (what a payer is told); the user-reachable handlers of
`telegram.py` (`/help`, card buttons, `_admin_only`, the command menu);
`docs/bot.md` (languages), `docs/billing.md`, `docs/product/vision.md`,
`milestones.md`, and the UX, Support, Plans and Team sections of
`decisions.md`.
Not covered: rendering on a real phone (no staging token — the UX pass said
the same); `groups.py` beyond its texts; the admins' own reports (`/stats`,
`/status`) for copy, except where they leak to users.

## Findings

### R09-001 [P1] `/support` says «Бот бесплатный: мы не просим оплату» in a bot that sells plans
- **Where:** `src/tgparser/delivery/texts.py:1711` (`support_screen`), `texts_en.py:1205`
- **Category:** copy
- **What:** The anti-scam paragraph was written when the bot was free
  (decisions.md, Support) and was not revisited when Plans and Team were
  added the same day. It now tells every user that the bot is free and that
  anyone asking for payment is a scammer — while `/tariff`, the trial's end
  notice and the daily-cap line ask them to pay.
- **Scenario:** A trial user gets «Тариф Plus закончился… Вернуть - кнопкой
  ниже», opens `/support` to ask how to pay, and reads «Бот бесплатный: мы не
  просим оплату… это мошенник». Either they distrust the real invoice, or the
  paragraph stops protecting them: a scammer writing «оплати Pro мне в личку»
  sounds like the bot's own `/tariff`. It is also a false statement about a
  paid service.
- **Evidence:** screens_ru #102: «<b>Это наши единственные аккаунты.</b> Бот
  бесплатный: мы не просим оплату, пароли, коды из Telegram и доступ к
  аккаунту.» EN #102: «The bot is free: we never ask for payment, …».
- **Fix:** Effort S. Replace the sentence in both files:
  - RU: «<b>Это наши единственные аккаунты.</b> Платят только кнопкой в
    /tariff - бот сам выставляет счёт. Мы никогда не просим перевести деньги
    в личку и не спрашиваем пароли, коды из Telegram и доступ к аккаунту.
    Если кто-то пишет от нашего имени и просит такое - это мошенник, не
    отвечай ему.»
  - EN: «<b>These are our only accounts.</b> You only ever pay with the
    button in /tariff - the bot makes the invoice itself. We never ask you to
    send money in a private message, and never ask for passwords, Telegram
    codes or access to your account. If someone writes in our name and asks
    for any of that, it's a scammer - don't answer.»
- **Confidence:** reproduced (screens #102, both languages)
- **Decision:** decisions.md → Support («they never ask for money»). Taken
  before Plans existed; it now contradicts decisions.md → Plans.

### R09-002 [P1] Paying in crypto: no instructions for a first-timer, no invoice number, and a failed or short payment is never told to the payer
- **Where:** `texts.py:603-624` (`terms_screen`, `invoice_text`),
  `billing.py:322-345` (`_check_payment`), `billing.py:58` (`ACCURACY = 1`)
- **Category:** ux
- **What:** The whole of what a user is told about paying is «Оплата -
  криптовалютой» and «Оплата криптовалютой по кнопке ниже, счёт действует
  час». Nothing says which coins or networks, that the sum must arrive
  whole (the exchange's withdrawal fee on top — the invoice tolerates 1%),
  that there is no card payment, what to do if the hour ran out, or whom to
  write to with which number. The invoice id (`#payment_id`) is in the
  admins' alerts only. When Heleket reports `wrong_amount`, a refund or a
  hold, the admins are alerted and the user hears nothing; an expired
  invoice is closed silently. A second tap on the same term re-shows an
  invoice up to 55 minutes old (`open_invoice`: `since = now - LIFETIME +
  300`) under the same «счёт действует час», with five minutes left —
  show the end time («до 14:35 МСК») instead.
- **Scenario:** The target user — a CIS freelancer who has never paid in
  crypto — withdraws 20 USDT from an exchange to the Heleket address; the
  exchange takes its 1 USDT fee out of the amount, 19 arrive (5% short),
  status `wrong_amount`. The user sees no plan, no message, no number to
  quote; the admins see «Счёт #41 пользователя 123: статус wrong_amount» and
  must find them. Many first-timers simply never get past the provider page.
- **Evidence:** notices.out «🧾 Счёт: Pro на 1 месяц - $20 / Оплата
  криптовалютой по кнопке ниже, счёт действует час. Как только платёж
  подтвердится, тариф включится сам и я напишу.»; `billing._check_payment`:
  `elif status in TROUBLE …: await alert(texts.payment_trouble(...))` — no
  user notice on that branch or on `UNPAID`.
- **Fix:** Effort S for copy, M for the notices.
  - `invoice_text` RU: «🧾 <b>Счёт №{id}: {план} на {срок} - ${сумма}</b>\n\n
    Как оплатить:\n1. Нажми «💳 Оплатить» - откроется страница платёжного
    сервиса Heleket.\n2. Выбери монету и сеть (например, USDT в сети TRON)
    и переведи ровно указанную сумму с кошелька или биржи. Комиссию биржи
    за вывод добавь сверху: если придёт меньше, тариф не включится сам.\n
    3. Счёт действует час. Как только платёж подтвердится, тариф включится
    сам и я напишу.\n\nКартой оплатить нельзя. Что-то пошло не так - напиши
    в /support и назови номер счёта.»
  - EN: «🧾 <b>Invoice #{id}: {plan} for {term} - ${sum}</b>\n\nHow to pay:\n
    1. Tap “💳 Pay” - the Heleket payment page opens.\n2. Pick a coin and a
    network (USDT on TRON, for example) and send exactly the amount shown
    from your wallet or exchange. Add the exchange's withdrawal fee on top:
    if less arrives, the plan won't turn on by itself.\n3. The invoice is
    valid for an hour. As soon as the payment is confirmed, the plan turns
    on and I'll let you know.\n\nCards are not accepted. If something went
    wrong, write to /support and quote the invoice number.»
  - A user notice for `TROUBLE` (RU «⚠️ Платёж по счёту №{id} пришёл, но
    тариф сам не включился (сумма меньше счёта или платёж задержан). Мы уже
    знаем и разберёмся - или напиши в /support с номером счёта.» / EN «⚠️ A
    payment for invoice #{id} arrived, but the plan didn't turn on by itself
    (less than the invoice, or the payment is on hold). We already know and
    will sort it out - or write to /support with the invoice number.»), and
    optionally one for an invoice that expired unpaid.
- **Confidence:** high
- **Decision:** decisions.md → Plans: "Money that moved with no plan of it
  is the admins'… No automatic partial credit." That decides who fixes it,
  not that the payer is left uninformed.

### R09-003 [P1] No terms of service, privacy policy or refund policy anywhere, for a bot that takes money
- **Where:** absent: no text in `texts.py`, no command, no link on `/tariff`,
  the invoice or `/help`; nothing in `docs/`.
- **Category:** legal
- **What:** A stranger pays $10-490 with no offer (публичная оферта) shown or
  linked, no statement of what is bought (a feed "as is", no guarantee of
  volume), no refund rule, and no privacy notice for what the bot keeps
  (Telegram id, name, username, settings, every card sent and every tap,
  joined/active times, payments). There is no `/terms` or `/privacy`, and
  `/stop` keeps all data with no way to delete it.
- **Scenario:** A Team buyer pays $490 for a year, the feed in their niche
  turns out thin, they ask for a refund: there is nothing to point to either
  way. Heleket's merchant onboarding and Telegram's bot terms both expect
  the merchant's terms and privacy policy to exist and be reachable.
- **Evidence:** `grep -ri 'оферт\|privacy\|конфиденц\|refund\|возврат'` over
  `src docs` finds only Heleket's status names.
- **Fix:** Effort M (the texts are the owner's/lawyer's; the code is S): a
  public page (Telegraph is enough) with the offer, refund rule and privacy
  policy; a line on `/tariff`'s first screen and on the invoice — RU «Оплачивая,
  ты принимаешь условия: {ссылка}.» / EN «By paying you accept the terms:
  {link}.»; `/terms` (or a «📄 Условия» button under `/support`); the same
  link set as the bot's privacy policy in BotFather; a «delete my data» path
  (see R12). Cross-reference R12.
- **Confidence:** high

### R09-004 [P2] The trial is never called a trial, and nobody is told what comes after it until the day before
- **Where:** `texts.py:563-570` (`plan_line`), `:271` (`done_text`), `:646`
  (`ending_notice`); `texts_en.py` same names
- **Category:** ux
- **What:** A new user's plan line reads exactly as a paid one: «💳 Тариф
  Plus до 26.11.2026» on «Готово», in `/settings` and on `/tariff` — where a
  «Plus - $10 в месяц» button sits under it. Neither «пробный»/«бесплатно»
  nor what follows (Free: 3 cards a day, 2 h late) is said until the
  reminder 24 h before the end, which says «Продлить» of something never
  bought. The greeting says «Первые 5 дней - тариф Plus бесплатно» without
  what Plus is or what it costs after.
- **Scenario:** A user finishes setup and reads «Тариф Plus до 26.11.2026»:
  "did it just subscribe me?". On day 6 their feed silently becomes 3 cards
  a day, two hours late — the cue to pay arrives as a surprise at whatever
  hour the trial started (the reminder is exactly `paid_until - 1 day`).
- **Evidence:** screens_ru #25, #50, #63; notices.out `ending_notice`
  «⏳ Тариф Plus закончится 22.11.2026. Потом - Free: … Продлить - кнопкой
  ниже.»
- **Fix:** Effort S-M. Know a trial (no settled payment, or a `trial` flag
  set by `finish_setup`), and word it:
  - `plan_line` RU «🎁 Пробный Plus до 26.11.2026 - бесплатно» / EN «🎁 Free
    Plus trial until 26 Nov 2026».
  - `done_text`, after it, RU «Платить ничего не нужно. Потом лента
    продолжит работать на Free: до 3 карточек в день, с задержкой 2 ч. Plus
    без ограничений - $10 в месяц, /tariff.» / EN «You don't need to pay
    anything. After that the feed keeps running on Free: up to 3 cards a
    day, 2 hours late. Plus with no limits is $10 a month - /tariff.»
  - `ending_notice` for a trial: RU «⏳ Пробный Plus заканчивается
    {дата}. Потом - Free: …. Оставить Plus - $10 в месяц, кнопкой ниже.» /
    EN «⏳ Your free Plus trial ends on {date}. After that - Free: …. Keep
    Plus for $10 a month with the button below.»
- **Confidence:** reproduced (screens #25, #50, #63; notices.out)

### R09-005 [P2] The price is not visible before setup: the greeting names «Plus» without a price, and `/tariff` refuses until setup is done
- **Where:** `texts.py:175` (`greeting`), `account.py:1174` (`cmd_tariff`)
- **Category:** ux
- **What:** The first screen says «Первые 5 дней - тариф Plus бесплатно» and
  nothing about what Plus is, that a free plan exists after it, or any
  price. A stranger who types `/tariff` to check before investing a minute
  gets «Лента ещё не настроена». Only `/help` (a 2 000-character rich
  message) has the plans. For an ad-driven audience "what does it cost" is
  the first question.
- **Fix:** Effort S. Greeting, after the trial line — RU «Потом - бесплатно
  до 3 карточек в день или Plus за $10 в месяц без ограничений.» / EN «After
  that - free with up to 3 cards a day, or Plus with no limits for $10 a
  month.» And let `/tariff` show the plans screen (read-only, with a
  «🚀 Настроить ленту» button instead of buy buttons) to someone not set up.
- **Confidence:** reproduced (screens #1, #34-36; `cmd_tariff` → `_not_set_up`)

### R09-006 [P2] An English reader gets cards that are half Russian, and many CIS users are guessed into English
- **Where:** `account.py:159-169` (`_READ_RUSSIAN`, `speaks`); card body from
  stage 2 (`telegram._card`)
- **Category:** ux
- **What:** A card's title, summary, red flags and pay unit are written by
  stage 2 in Russian whatever the reader's language. The EN walk shows
  «📝 Gig · 💰 $20/час (≈ $3 200/mo)», «⚠️ сроки не названы», «📍 Берлин»,
  a Russian title and summary under English labels. Meanwhile every
  Telegram language but ru/uk/be/kk is guessed English — uz, ky, tg, az, hy,
  ka, tk users (the CIS the product targets) and the many Russian-speaking
  developers whose Telegram is in English get an English UI and Russian
  cards.
- **Scenario:** An Uzbek designer with Telegram in Uzbek opens the bot from a
  Russian ad, gets an English greeting, and then Russian cards; an English
  speaker from abroad gets cards they cannot read beyond the original post.
- **Evidence:** screens_en #110-#118.
- **Fix:** Effort S for the guess, M-L for the cards. Add `uz, ky, tg, az,
  hy, ka, tk` to `_READ_RUSSIAN` (the audience reads Russian; English is one
  tap away). For the cards, either (a) say so where English is chosen — EN
  `LANG_SET` «Now in English. Cards themselves are summarised in Russian
  for now; the original post is quoted as written.» — or (b) have stage 2
  write the title/summary/flags in English too (cost: tokens per post, not
  per user).
- **Confidence:** reproduced (EN cards); the audience share is plausible
- **Decision:** docs/bot.md → Languages, "What stays as it is" (a card is
  written in Russian whatever the reader's language). Still a risk once
  English is offered to strangers.

### R09-007 [P2] A quiet feed is never explained to the user: after the first 24 h sample, silence can last days
- **Where:** `texts.py:1051` (`sample_none`); no periodic message anywhere
- **Category:** ux
- **What:** The bot speaks after setup (sample or «ничего не нашлось - это
  нормально») and then only when a card comes. A narrow profile (Video +
  vacancies + remote + $2 000, or Free's 3/day 2 h late) can go days with
  nothing; the user cannot tell "the feed is thin" from "the bot is
  broken", and `/me`'s «фильтры скрыли N» is found only if they think to
  look. The owner sees them in `/users тихие`; the user sees nothing.
- **Fix:** Effort M. One message after N days (3?) without a card to an
  active user, at most once a week — RU «🔎 За 3 дня под твои настройки
  ничего не нашлось - лента работает, просто заказов такого вида мало.
  Фильтры скрыли 12 карточек: зарплата не указана - 8, офис - 4. Смягчить -
  кнопка ниже.» / EN «🔎 Nothing fit your settings in the last 3 days - the
  feed is working, there just haven't been many posts like that. Your
  filters hid 12 cards: no salary stated - 8, office - 4. Loosen them with
  the button below.» Through the outbox, honouring pause/stop.
- **Confidence:** high
- **Decision:** decisions.md → "A quiet feed is one that is on… No message
  is sent to a quiet user: the owner sees who they are… and decides." With
  hundreds of strangers the owner cannot hand-hold each; the first silent
  days are when users leave.

### R09-008 [P2] BotFather assets are neither in the code nor in the docs, and the English menu exists only after /start
- **Where:** `telegram.py:2400-2420` (`_publish_commands`)
- **Category:** ux
- **What:** The empty chat a stranger opens from an ad shows the bot's
  description ("What can this bot do?"), its short description (profile and
  shares) and picture — none is set by the code (`set_my_description`,
  `set_my_short_description`) or listed in any doc, so they are whatever
  BotFather holds today. The command menu is published in Russian for all
  private chats with no `language_code="en"` variant, so an English
  Telegram sees Russian commands until `/start` sets the chat's own.
- **Fix:** Effort S. At startup, `set_my_description` / `set_my_short_description`
  with `language_code` None (RU) and "en", from `texts.py`/`texts_en.py`,
  and `set_my_commands(..., language_code="en")` for private and group
  scopes. Proposed texts:
  - description RU (≤512): «Присылаю свежие заказы и вакансии для
    фрилансеров - разработка, дизайн, видео - как только они появляются в
    Telegram-чатах, на Reddit, Hacker News, LinkedIn и профильных форумах.
    Отсеиваю рекламу, резюме и спам. Фильтры по бюджету, зарплате, формату
    и странам. 5 дней Plus бесплатно, дальше - бесплатно 3 карточки в день
    или Plus за $10 в месяц. Жми «Старт» - настройка займёт минуту.»
  - description EN: «I send fresh freelance gigs and jobs - development,
    design, video - as soon as they appear in Telegram chats, Reddit, Hacker
    News, LinkedIn and industry forums. Ads, CVs and spam filtered out.
    Filters by budget, salary, work format and country. 5 days of Plus free,
    then 3 cards a day free or Plus for $10 a month. Tap Start - setup takes
    a minute.»
  - short (≤120) RU «Свежие заказы и вакансии для фрилансеров: разработка,
    дизайн, видео. 5 дней бесплатно.» / EN «Fresh freelance gigs and jobs:
    development, design, video. 5 days free.»
  - picture: a 640×640 logo; privacy policy URL (R09-003).
- **Confidence:** high (code); what BotFather holds now is unknown — see
  Questions.

### R09-009 [P2] An ad's `/start` payload is thrown away: no way to tell which ad brought whom
- **Where:** `account.py:1088-1129` (`cmd_start`)
- **Category:** ux (product metrics)
- **What:** `/start <payload>` is read only for `text_…` and `g<digits>`;
  anything else (`t.me/bot?start=vk_nov`) is ignored and not stored. The
  launch is ad-driven and `/stats` has the setup funnel and cohorts, but
  neither can be cut by source, and there is no referral link either.
- **Fix:** Effort S-M. Store the first `/start` payload on the user
  (`users.source`, `[A-Za-z0-9_-]{1,64}`), never overwrite it, show it in
  `/user` and split `/stats когорты` by it. A referral (`ref_<id>`) can then
  be built on the same column.
- **Confidence:** high

### R09-010 [P2] «Хочешь больше - добавь ниши или направления» advises what most users cannot do
- **Where:** `texts.py:1060` (`sample_none`), `texts_en.py:1010`
- **Category:** copy
- **What:** Shown right after setup when the last day had nothing. A
  profile holds one niche, and the shortest setup path already picks «Все
  направления»; a second niche is a second profile, which needs Pro. On
  the trial (Plus) neither half of the advice is possible.
- **Evidence:** screens_ru #31: «…Хочешь больше - добавь ниши или
  направления в /settings.» after #28-#29 chose «все направления».
- **Fix:** Effort S. RU «🔎 За последние сутки под твои настройки ничего не
  нашлось. Это нормально: заказы в нише приходят неравномерно, новое пришлю,
  как только найду. Если и дальше будет тихо - смягчи фильтры или выбери
  другие направления в /settings.» / EN «🔎 Nothing fit your settings in the
  last 24 hours. That's normal - posts come in waves; I'll send anything new
  as soon as I find it. If it stays quiet, loosen the filters or pick other
  areas in /settings.»
- **Confidence:** reproduced (screens #31)

### R09-011 [P2] `/stop` and `/pause` on a paid plan do not say the plan keeps running
- **Where:** `texts.py:883-896` (`PAUSED`, `STOPPED`), `texts_en.py:862-873`
- **Category:** ux
- **What:** A Plus/Pro/Team owner who stops the feed reads «Настройки
  сохранены, вернуться - /resume» and may assume the paid days are frozen
  too. They are not. After `/stop` even the day-before reminder and the
  «закончился» notice are skipped (`_send_row`: a body row needs
  `takes_messages`, false when stopped), so a stopped payer learns of the
  end only by coming back to a Free feed.
- **Fix:** Effort S. When `users.ends(user.plan)` and `paid_until`, append
  RU «Тариф {Plus} при этом идёт до {дата} - пауза его не останавливает.» /
  EN «Your {Plus} plan keeps running until {date} - pausing doesn't stop it.»
- **Confidence:** high

### R09-020 [P2] A user who stopped the bot and then pays gets no «Оплата получена» and stays stopped: paid, and no cards
- **Where:** `telegram.py:1855-1861` (`_send_row`, body rows need
  `reader.takes_messages`); `store.pay` / `billing.settle` leave `stopped`
  as it is; `/settings` and `/tariff` work for a stopped user (screens #92)
- **Category:** ux
- **What:** The payment notice is an ordinary outbox body row, and a
  stopped reader's body rows are skipped. Paying does not clear `stopped`
  either, so the user has the plan, receives no confirmation and no cards.
  For Team, the skipped notice is the one that carries «➕ Добавить в
  группу» (the group's screen in «Мои группы» still has it).
- **Scenario:** Trial ends → Free feels thin → `/stop`. A week later the user
  opens `/settings` (not `/start`, which would un-stop), «💳 Тариф» → Plus →
  pays. Nothing comes: no «Оплата получена», no cards. Their money worked,
  their screen says nothing; the next thing they write is to support, or a
  chargeback-style complaint.
- **Evidence:** `scratchpad/r09/stopped_pays.py`:
  ```
  plan after paying: plus stopped: True
  queued: ✅ <b>Оплата получена!</b>
    -> SKIPPED: no longer takes it
  ```
- **Fix:** Effort S. In `store.pay`, clear `stopped` for the payer (paying
  is the plainest "I want the feed"), and mark plan notices (paid, ending,
  ended) as transactional so `_send_row` sends them to a stopped user too —
  or at least the paid one. Cross-reference R01.
- **Confidence:** reproduced

### R09-021 [P3] A Free user's card never says it came two hours late, and `/help` in a group lists DM-only commands
- **Where:** `telegram._card` (no line for the plan's delay); `telegram.help_text`
  answered in groups as in a DM
- **Category:** ux
- **What:** (1) On Free every card waits 2 h, and the card shows only the
  post's time — the reason to pay is invisible where it is felt. (2) `/help`
  in a Team group lists `/tariff`, `/pause`, `/me`, `/stop`…, each of which
  answers «Это работает в личке» there.
- **Fix:** Effort S. (1) Under a Free card, one italic line — RU «⏳ <i>На
  Free карточки приходят через 2 ч. Сразу - на Plus: /tariff</i>» / EN «⏳
  <i>On Free, cards come 2 hours late. Right away - on Plus: /tariff</i>».
  (2) In a group, a short help: RU «Сюда приходят заказы и вакансии по
  ленте группы. «🙋 Беру» - взять карточку себе: кто нажал первым, тот
  взял. Настроить ленту - /settings (владелец и админы, в личке со
  мной).» / EN «Gigs and jobs for this group's feed come here. “🙋 Mine” -
  take a card: whoever taps first takes it. Feed settings - /settings (the
  owner and admins, in a private chat with me).»
- **Confidence:** high

### R09-012 [P3] Russian grammar: «Эта карточка старше 7 дней - взять его уже нельзя»
- **Where:** `texts.py:673` (`TAKE_GONE`) via `order_gone`
- **Category:** copy
- **What:** «его» refers to nothing in the sentence (the subject is
  «карточка», feminine). Shown as a window to a Team member who taps «Беру»
  on a week-old card.
- **Evidence:** notices.out «Эта карточка старше 7 дней - взять его уже
  нельзя.»
- **Fix:** RU `TAKE_GONE = "взять заказ уже нельзя"`; EN `"it can no longer
  be taken"` → `"the gig can no longer be taken"`. Effort S.
- **Confidence:** reproduced

### R09-013 [P3] «Заказ твой» / «Заказ уже взят» on a vacancy card in a Team group
- **Where:** `texts.py:669-687` (`TAKE_ON`, `TAKE_MINE`, `take_held`),
  `help_html` («взять заказ себе»), `GROUP_BOUND`; EN «The gig is yours»
- **Category:** copy
- **What:** A Team group gets vacancies too (its profile may be «Вакансии»),
  and «Беру» on a vacancy answers «Заказ твой». Word the toasts by the card,
  or neutrally.
- **Fix:** RU «Карточка твоя - остальные это видят. Нажми ещё раз, чтобы
  отпустить», «Уже твоя - обновил», «Уже взяли: {имя}. Отпустить может
  только тот, кто взял»; EN «It's yours and the others see it - tap again to
  let it go», «Already yours - updated», «Already taken by {name}. Only the
  one who took it can let it go.» Effort S.
- **Confidence:** high

### R09-014 [P3] «Ещё 4 карточки скрыли твои фильтры» when nothing was found
- **Where:** `texts.py:1057` (`sample_none`)
- **Category:** copy
- **What:** «Ещё» means "in addition", but the sentence before says nothing
  was found.
- **Fix:** RU «🔎 За последние сутки под твои настройки ничего не прошло:
  твои фильтры скрыли {N} карточек - их можно смягчить в /settings. Новое
  пришлю, как только найду.» EN is already right («Your filters hid 4
  cards»). Effort S.
- **Confidence:** reproduced (notices.out)

### R09-015 [P3] Team's screen repeats itself: «в группу: … - в Telegram-группу, с кнопкой «🙋 Беру». Кто нажал «🙋 Беру» первым…»
- **Where:** `texts.py:710-728` (`team_screen`), `texts_en.py:685`
- **Category:** copy
- **What:** `plan_gives("team")` already ends with «- в Telegram-группу, с
  кнопкой «🙋 Беру»», and the sentence around it says the group and the
  button again.
- **Evidence:** notices.out «Карточки приходят не в личку, а в группу: до 5
  профилей, все карточки, сразу - в Telegram-группу, с кнопкой «🙋 Беру».
  Кто нажал «🙋 Беру» первым, тот взял заказ, - остальные видят, кто.»
- **Fix:** RU «Карточки приходят не в личку, а в вашу Telegram-группу: до 5
  профилей, все карточки, сразу. Под каждой - кнопка «🙋 Беру»: кто нажал
  первым, тот взял, остальные видят, кто.» EN «Cards go to your Telegram
  group instead of your private chat: up to 5 profiles, all cards, right
  away. Each has a “🙋 Mine” button: whoever taps first takes it, and the
  others see who.» Effort S.
- **Confidence:** reproduced

### R09-016 [P3] `/help`'s plans say Team is «$49 в месяц» without «за группу»
- **Where:** `texts.py:1749-1751`, `texts_en.py:1244-1246` (`help_html`)
- **Category:** copy
- **What:** `/tariff` says «$49 в месяц за группу»; `/help` drops it, so
  Team reads as a $49 personal plan next to Pro at $20 with the same limits.
- **Fix:** reuse `plans_screen`'s ` за группу` / ` per group`. Effort S.
- **Confidence:** reproduced (screens #101)

### R09-017 [P3] The upgrade rule «оставшиеся дни пересчитаю по цене» is opaque
- **Where:** `texts.py:603-604` (`terms_screen`), `texts_en.py:579-580`
- **Category:** copy
- **What:** «при переходе с Plus на Pro оставшиеся дни пересчитаю по цене» /
  «I convert the days left by price» — a user cannot tell whether days are
  lost. `users.extend` turns 10 days of Plus into 5 of Pro.
- **Fix:** RU «Выбери срок. Оплата - криптовалютой. Срок прибавится к
  текущему. Если переходишь с Plus на Pro, оставшиеся дни Plus станут днями
  Pro по цене: 2 дня Plus = 1 день Pro.» EN «Pick a term. Payment is in
  crypto. The term is added to what you have left. If you switch from Plus
  to Pro, your remaining Plus days become Pro days at the price ratio: 2
  Plus days = 1 Pro day.» Effort S.
- **Confidence:** high

### R09-018 [P3] English copy that reads translated
- **Where:** `texts_en.py`, the lines below
- **Category:** copy
- **What / Fix:** current → proposed (RU unchanged):
  - `STOPPED` «⏹ OK, I'm sending nothing from now on - neither cards nor the
    bot's news. Your settings are kept; to come back - /resume.» → «⏹ OK, I
    won't send you anything else - no cards, no announcements. Your settings
    are saved; to come back, send /resume.»
  - `ALREADY_STOPPED` «I'm already sending nothing.» → «I've already stopped
    sending you anything. To come back, send /resume.» (same for `_NEW`)
  - `BANNED` «Access to the bot is closed.» → «Your access to this bot has
    been blocked.»
  - `plans_screen` «Pick a plan with a button below - the term and the sum
    come next.» → «Pick a plan below - you'll choose the term and see the
    price next.»; «A feed for a group - “👥 Team for groups”: your own plan
    stays as it is.» → «For a team's group chat, see “👥 Team for groups” -
    it doesn't change your own plan.»
  - `PAUSED` «The bot's rare news will still come; to get nothing at all -
    /stop.» → «You'll still get the occasional announcement; to get nothing
    at all, send /stop.»
  - `TITLE_ONLY` «This is only the title - the description is behind the
    button below» → «Only the title came through - open the post for the
    full description»
  - `TAKE_OFF` «Let go - the card is free again» → «Released - the card is
    free again»
  - `NOT_SET_UP` «… tap the button below or /start.» → «… tap the button
    below or send /start.»
  - `money()` is shared, so EN shows «$1 000», «$3 200»; English readers
    expect «$1,000». Give `texts_en` its own `money` with a comma (the
    `\$\d{4,}` rule still passes).
  - Card dates «21.11 00:04 MSK» are dd.mm; for EN write «21 Nov 00:04 MSK»
    (the `_MONTHS` table exists).
  Effort S.
- **Confidence:** high

### R09-019 [P3] Small Russian copy items
- **Where:** `texts.py`
- **Category:** copy
- **What / Fix:**
  - The vocabulary says the bot «присылает» and never «показывает», but
    `greeting`, `SUMMARY_ASK` and `DONE_TEXT` say «сразу покажу» / «Сейчас
    покажу» (test_ux's `NEVER` checks «показыва», not «покажу»). → «сразу
    пришлю, что нашлось за последние сутки». Add «покаж» to `NEVER`.
  - `sections_body` at step 1 of a stranger's setup: «Один раздел на
    профиль. Нужны оба - это второй профиль, на тарифе Pro.» — «профиль»
    and «Pro» are not yet defined. → «Выбери одно. Нужны и заказы, и
    вакансии - второй раздел добавишь потом в /settings, на тарифе Pro.» /
    EN «Pick one. Need both gigs and jobs? You can add the other later in
    /settings, on the Pro plan.»
  - `_admin_only` (`telegram.py:215`) answers a curious user who typed
    `/stats` in Russian only, also in an English chat: «Эта команда только
    для админов. /help - что доступно всем.» → move to `texts`, EN «This
    command is for admins only. /help - what everyone can use.»
  - `READS` promises «LinkedIn и профильные форумы» whatever this host
    reads; when the mailbox is off those two never come. Build it from
    `account.places()` like the sources screen.
  - The three-month and twelve-month prices are cheaper (Plus $25 / $100
    vs $30 / $120) but the buttons do not say so: «3 месяца - $25 (-17%)»,
    «12 месяцев - $100 (-17%)».
  Effort S each.
- **Confidence:** reproduced / high

## Checked and found sound
- **The setup** (#1-#31): three questions and a summary, 7 taps to the first
  cards, a way back from every screen, every filter answered by its default
  and explained in place (the hourly-to-month rule, LinkedIn's missing
  salaries). A stranger can finish it without reading anything else.
- **Leaving and coming back** (#32-#49, #83-#100): every command before
  setup leads to setup; `/stop`, `/pause`, `/resume`, `/start` after each
  say the state first and offer the switch; free text and unknown commands
  answer with the state and where things are; stale buttons get a toast and
  the current screen. No dead ends found.
- **Finding settings**: «⚙️ Настройки» under every answer, the menu shows
  state and plan first; support is in the menu, in `/help`, in the unknown
  answer and the ban notice.
- **RU/EN parity**: every user-facing name in `texts.py` exists in
  `texts_en.py` with the same branches (held by `tests/test_lang.py`); no
  Russian left in the EN screens except the card body (R09-006) and the
  admin-only refusal (R09-019); no untranslated English in RU.
- **Telegram rendering**: tags balanced, user and group names escaped in
  every screen that names them (`_title`, `who`, `group_who`); `/help`'s
  `&#x27;` in EN is decoded by rich HTML and unescaped by `_flat` in the
  fallback; button labels within phone width (profile buttons fall back to
  icons past 34 chars); command descriptions within 40 chars.
- **Admin text in a user's flow**: none besides `_admin_only`; the owner's
  sections of `texts.py` are reachable only behind `_admin_only`.
- **Group onboarding for Team** (rendered in notices.out): the steps are
  numbered on the Team screen, the payment notice carries the add link,
  the group gets a «Лента подключена» line, an unbound group is told how,
  a muted/removed bot tells the owner what to do.
- **Cards**: title, section and pay first; closed chats and title-only
  LinkedIn listings explain the button; the original is folded.
- **What vision.md promises a user** (sections, niches, filters, a card per
  match, «Отписал», personal stats, pause/stop, the sample after setup, the
  trial) is all there.

## Questions for the owner
- Are `HELEKET_MERCHANT`/`HELEKET_KEY` set in production? Without them every
  user who taps a term gets «Оплата скоро появится - пока напиши @…», and
  the first trials end five days after launch. (M6's "real invoice paid end
  to end" box is still unticked.)
- What does BotFather hold now for description, about, picture and privacy
  policy? (R09-008)
- The trial is Plus, so a user who wants both orders and vacancies (two
  profiles) cannot try that without paying $20. Trial Pro instead?
- «Отписал» was left to you by the UX pass; with strangers, the
  «отписался»/unsubscribe misreading is more likely. Rename to
  «Откликнулся» (matches «Отклики» in `/me`)?
- A referral (a free week for both sides) is cheap once R09-009 stores the
  start payload. Wanted for launch?

## Noticed outside my scope
- Telegram's bot terms require digital goods sold inside a bot to be paid in
  Telegram Stars; an external crypto gateway for a bot subscription may be
  challenged — R12 (plausible, needs a reading of the current terms).
- No way for a user to delete their data; `/stop` keeps everything — R12.
- `billing._check_payment` closes expired invoices silently and alerts
  `TROUBLE` to admins only (R09-002's copy side) — the money side is R01's.
