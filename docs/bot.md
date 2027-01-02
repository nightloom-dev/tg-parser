# The bot: users, commands, the owner's view, health, «Отписал», «Блок» and a group's «Беру»

## Commands

| Command | Where | Who | Effect |
|---|---|---|---|
| `/start` | DM | anyone | a new user: the greeting and the setup; one who left the setup with its questions answered: the summary, to finish from; one who has set up: their settings and the menu, and the feed back on if `/stop` had stopped it («С возвращением! Лента снова включена.», or «С возвращением! Лента пока на паузе» and the button that turns it on, when a pause from before `/stop` still holds) |
| `/settings` | DM | anyone | the menu: whether the feed is on, the plan, the settings in words, and section, niche and sub-niches, budget, salary, work format, countries — each changed on its own — a new profile, the plans, the user's numbers and pause or resume; with several profiles, a button each; before setup, the setup (see [billing.md](billing.md#profiles)) |
| `/tariff` | DM | anyone | the plan and until when, what each plan gives and costs, and a button per plan, which opens its terms — a button each, with the sum, to pay; «👥 Team для группы» under them, a group's feed (see [billing.md](billing.md)) |
| `/start <token>` | group | anyone | sent by Telegram when the bot is added by a Team payment's link: binds the group to that payment and says so; with no token or one used up, how a feed is connected — or, in a group bound already, that it is (see [Team](#team-a-feed-into-a-group)) |
| `/settings` | group | anyone | who sets the group's feed up — its owner and its admins — with a button to its settings in the DM; in a group with no feed, how one is connected |
| `/here` | group | its owner, its admins | in a group with topics, the feed goes to the topic it is sent in — sent in General, back to General; in a group with none, that there are none |
| `/me` | DM | anyone | their own numbers: the cards that came and their own «Отписал» («📨 Отклики») today, in the last 7 and 30 days and in all, a line a range; the last week by section, niche and where they came from; what their own filters kept from them this week, and how many posts their plan did (Reddit's, on Free and Plus); and before any of it that the feed is paused or stopped, if it is, with the button that turns it on; «⚙️ Настройки» under it (see [stats.md](stats.md)) |
| `/pause`, `/resume` | DM | anyone | no cards for now, settings kept, the bot's rare news still coming — and the answer says that what is found meanwhile is not sent afterwards / new cards again (`/resume` undoes `/stop` too). `/pause` after `/stop` changes nothing and says the feed is stopped already. On a plan with an end date the answer adds that the plan runs on until that day, its days not frozen (`texts.plan_runs`) |
| `/stop` | DM | anyone | nothing at all, settings kept — the menu says «не присылать ничего, даже новости бота», and `/pause`'s own answer names it, so the two are not taken for each other; `/resume` brings them back, and so does `/start`, which leaves a pause from before in place. On a plan with an end date the answer says until when it runs, as `/pause`'s does: a stopped user is not sent the reminder the day before it ends |
| `/support`, `/paysupport` | anywhere | anyone | whom to write to — the team by name (`SUPPORT_CONTACT`, the team's own @x0Naezo and @unwinned when unset), a «Написать @…» button that opens each one's chat, what to write about — a payment, with its invoice number — and that these are the only accounts, that payment is only the invoice `/tariff` makes, and that they never ask for money in a private message, passwords, codes or access; under it, in the DM, «⚙️ Настройки» once set up and «🚀 Настроить ленту» before. The same screen as «🛟 Поддержка» in `/settings`. `/paysupport` is the same command: Telegram's terms for bots that sell (§6.2.1 of the Bot Developer Terms) want it answered. It makes nobody a user |
| `/help` | anywhere | anyone | what the bot does, the two sections, the buttons on a card, the commands, whom to write to with a question or a missing niche (the support team, and `/support`), the plans; plus the admin part if you are one, in your DM only — in a group, an admin's `/help` is the group's |
| `/status` | DM | admin | are the sources and the models alive, what is the queue, what is configured |
| `/llm [days]` | DM | admin | every model of every chain: answering, paused and until when, the reserve, the providers, and who answered how much |
| `/logs [service] [n]` | DM | admin | the last log lines, filtered by service |
| `/mail [n]` | DM | admin | the last letters the mailbox reader handled |
| `/last [n]` | DM | admin | redraw the newest order cards, the doubtful ones and those with no niche included, each marked with how many users got it, are still owed it or lost it |
| `/add <@chat\|r/sub> …` | DM | admin | monitor a Telegram chat, channel, `t.me/+hash` invite, or a subreddit; several at once separated by spaces, commas or newlines. For a chat the answer says which country its last messages give away; adding it again looks once more |
| `/remove <@chat\|id\|r/sub>` | DM | admin | stop monitoring it |
| `/geo [<feed> <CC>\|<feed> -\|<feed> auto]` | DM | admin | the country of a feed whose posts name none — `/geo r/daily_techjobs_india IN` — for the countries' filter. A feed with Cyrillic posts gets one by itself, out of what they give away; `/geo` is for one that gives nothing away or is taken wrong. `-` is no country, whatever its posts say, `auto` leaves it to them again, no argument lists every feed that has one, with who set it or «по его постам». The feed as `/list` names it: `r/sub` (or its link, `/r/sub/`), its key (`reddit:sub`, `telegram:-100…`), a chat's id or title, refused when a title is two feeds'; the country a real one's code, never a region's ("EU") or a made-up one, which no user could leave out. For the posts read from then on; see [pipeline.md](pipeline.md#what-is-read-out-of-a-post) |
| `/off <telegram\|reddit\|hn\|boards\|mail>`, `/on …` | DM | admin | stop reading a whole platform with no deploy / read it again; without a name, every platform this host reads, on or off, with the command that switches it. Kept in the database, so a restart or a deploy leaves it as it was; see [Switching a platform off](#switching-a-platform-off) |
| `/block <key\|id\|handle> …` | DM | admin | block an author who has no card to press «Блок» on, if the journal saw them post: by the key `/blocked` prints, a Telegram id, an `@username`, a `u/name` or a forum or HN handle; several at once separated by commas or newlines — or spaces, between entries marked with `@`, `u/` or a key — blocked all together or not at all |
| `/blocked` | DM | admin | every blocked author, from «Блок» or `/block`: name, key, who blocked and when |
| `/unblock <key\|name>` | DM | admin | lift a block, by the key `/blocked` prints, by the name (`@` and case do not matter) or by the id |
| `/list [telegram\|reddit\|hn\|boards\|mail]` | DM | admin | one message per platform — its icon on the heading (`💬` Telegram, `👽` Reddit, `🟧` Hacker News, `📋` job boards, `📬` forum mail) — with its feeds and ids, then how many users get cards; with a name, that platform alone. A list past 200 lines, a full one of 300 subreddits, comes in parts marked `1/2`, `2/2`, since a rich message takes 500 blocks and a line is two |
| `/stats [days] [telegram\|reddit\|hn\|boards\|mail\|key\|дни\|когорты]` | DM | admin | the users and their cards — the setup funnel, the speed of the feed and the quiet feeds with them — the totals, then one report per platform; with a name, that platform alone; `когорты`, the users by the week they joined (see [stats.md](stats.md)) |
| `/users [тихие\|топ\|все]` | DM | admin | how many users there are, joined today and this week, got set up; how many were sent a card this week and how many came to the bot themselves; whose feed is on, and who is paused, stopped, unreachable or banned; what the ones whose feed is on chose and how they set their filters; the ten newest, each with the `/user_<id>` that opens them. `тихие`: whose feed has been on all week and sent nothing; `топ`: who pressed «Отписал» most this week, and who was sent most cards; `все`: every user, newest first, a line each as the ten newest are, over as many messages as it takes (see [The owner's view](#the-owners-view)) |
| `/user <id\|@username>`, `/user_<id>` | DM | admin | one user: their state, plan — and whether it is the trial, paid for (by which invoice) or given by `/plan` — when they joined and were last active, the Team groups they pay for — each with its chat id, plan and state — their last five invoices — number, plan and term, sum, status and when — their settings in words, and what `/me` shows them — their cards and «Отписал», and what their filters kept back — with how the week's posts stand against their settings; past one message — a Pro user's five full profiles can be — in parts, a whole line each. `/user_<id>` is the same command written as one word, so that a line of `/users` opens its user by a tap |
| `/ban <id\|@username>`, `/unban …` | DM | admin | close the bot to a user — no cards, no broadcast, «Доступ к боту закрыт» to everything, with whom to write to if it is a mistake (the support team) — and drop whatever was queued for them / open it again; an admin cannot be banned, and is told why |
| `/forget <id\|@username>` | DM | admin | erase one person's data on their request: first what goes and what stays — a plan running among what goes, until when and whether paid, and their payments, paid and open — with «🗑 Стереть» and «Отмена», which erases nothing if their record, plan, payments, groups or ban changed since the preview; then their record, settings, own numbers, «Отписал», the cards written down as theirs and what was owed to them, their «Беру», and a Team group of theirs that no longer runs. Their payments stay, without the link to the provider's page; a banned person keeps the id and the ban. Refused for an admin, and while they pay for a group whose feed runs (see [Personal data](#personal-data-and-a-request-to-erase-it)) |
| `/plan <id\|@username\|chat id> [plan] [days]` | DM | admin | a user's plan and when it ends, shown or set — for `days`, or with no end; a group's by its chat id (negative), which takes a group's plan only; a group's plan for a person makes a new group of theirs and DMs them the link that adds the bot; a plan that is not in `users.plans()` is refused with the list (see [billing.md](billing.md#the-admins)) |
| `/invoice <number>` | DM | admin | one invoice, by the number every notice about money tells its payer to name to support (`17`, `#17` or `№17`): the payer with their `/user_<id>`, plan, term and sum — and the group, for Team — the status with the provider's last word, when it was opened and paid or closed, and the order id and uuid Heleket's cabinet finds it by — or, in Telegram Stars, its payload and Telegram's id of the payment; never the payment page's link (see [The owner's view](#the-owners-view)) |
| `/refund <number>` | DM | admin | the Telegram Stars paid on an invoice back to its payer, and the invoice marked `refunded`; the plan they bought is left as it is, for `/plan` to set (see [billing.md](billing.md#the-admins)) |
| `/promo [code percent people DD.MM.YYYY HH:MM]` | DM | admin | the promo codes: every one with its percent, its end, the time left and how many people have taken it; with terms, a code made, or the one of that name given these; `/promo <code> стоп` ends it now (see [billing.md](billing.md)) |
| `/broadcast <text>` | DM | admin | a message to every user: a preview first, exactly as they will get it, saying whom it reaches — paused users and those who have not finished setup included — with «📣 Отправить» and «Отмена»; a report when it has gone out |
| 📨 «Отписал» on a card | anywhere | anyone | mark that you wrote to the client: your own mark, on your own card only — the button turns into «✅ Отписал», nobody else's card changes and no name is shown; `/stats` and `/me` count it; tap again to take it back |
| 🚫 «Блок» on a card | anywhere | admin | on an admin's own card only: the author is a bot, nothing they post on that platform is read from now on, and every admin's card of theirs says who blocked them; «🔓 Разблокировать» lifts it |
| 🙋 «Беру» on a group's card | group | anyone in it | take the order: the first tap wins, the card shows «✋ Взял: <имя>» to everyone, a tap by anyone else is told who has it, and the one who took it lets it go with the same button (see [«Беру»](#беру-a-groups-card-taken)) |

The list is published to Telegram's own command menu at startup
(`set_my_commands`), in Russian for a Telegram in `ru`, `uk`, `be` or `kk` and
in English for every other, in three scopes: everyone in a DM sees the users'
commands (`PUBLIC_COMMANDS`, worded in `texts.COMMANDS`, with `/stop` beside
`/pause` and `/resume`, `/support`, `/paysupport` and `/help` last), a group sees
`/settings`, `/here` and `/help` (`texts.GROUP_COMMANDS`), and each id in `ADMIN_IDS` gets the users' commands and theirs in
their own chat — so the admin commands are never advertised to a group,
and `/help` adds the admins' part only in an admin's DM.
Nor do they work in one: an admin is often in a customer's Team group, for
support, and `/users`, `/user` or `/last` typed there by habit would show the
whole group other users' names, plans and the admins' cards. `_admin_only`
answers an admin's command only in the admin's DM; in a group it does
nothing and says «Команды админов работают только в личке со мной».
An admin who has never written to the bot has no chat to scope to; they get no
menu until they do, which is the same reason alerts cannot reach them either.

Cards go to the DMs of the users who get cards (below) and whose settings the
post matches, and into the groups on Team whose settings it matches
([Team](#team-a-feed-into-a-group)). With nobody set up a card is stored
and counted and reaches no one, and the admins are told so once a day; an
alert of it that reached no admin is kept and tried again on its own, as the
outbox's are ([below](#users-setup-settings-and-who-gets-cards)), not by the
next card, which would wait out a Telegram that is down for every admin.

## Users: setup, settings and who gets cards

A user is whoever pressed `/start` in a DM. The `users` table keeps for each
their Telegram id (which is also their DM's chat id), name and username as
Telegram last showed them, when they joined and were last active, their
plan and when it ends, the furthest step of the setup they saw (`reached`,
for the funnel in [stats.md](stats.md)), and the flags below. Their settings are profiles, in the `profiles` table — one
section, one niche and the filters each ([billing.md](billing.md#profiles)).
`core/users.py` has the record (`User`) and the settings of one profile
(`Settings`); `core/store.py` the tables and their functions; `delivery/account.py` the screens and the commands; and
`delivery/texts.py` every word a user reads, in one place.

**Settings**, in the keys and codes of what is read out of each post
(`core/facts.py`), so that the matching compares them as they are:

| Field | Values | Compared with the post's |
|---|---|---|
| `sections` | `order` or `vacancy` — one a profile (a profile from before profiles may have both) | `section` |
| `niches` | `{niche: "*" \| [sub-niche, …]}` — catalog keys, one niche a profile; `"*"` is the whole niche, sub-niches added to the catalog later included | `niches` |
| `min_budget_usd` | 0 (any), 50, 100, 300, 1000 — `users.BUDGETS` | `budget_usd`, orders only |
| `show_no_budget` | whether an order with no dollar budget is wanted | `budget_usd` is `null` |
| `min_salary_usd` | 0 (any), 500, 1000, 2000, 3000, 5000 a month — `users.SALARIES` | `budget_usd`, vacancies only: a salary is stored as a month of it |
| `show_no_salary` | whether a vacancy with no dollar salary is wanted | `budget_usd` is `null` |
| `exclude_formats` | `remote`, `office`, `hybrid` — the formats left out, never all three | `work_format`, vacancies only |
| `exclude_countries`, `exclude_currencies` | ISO 3166-1 alpha-2 and ISO 4217 codes, set in pairs from `users.MARKETS` (Russia and RUB, Belarus and BYN, Ukraine and UAH, Kazakhstan and KZT, Uzbekistan and UZS, India and INR, Pakistan and PKR, Bangladesh and BDT, Nigeria and NGN, the Philippines and PHP, Indonesia and IDR, Vietnam and VND, Egypt and EGP, Turkey and TRY, Brazil and BRL, Canada and CAD, the UK and GBP, Australia and AUD; each currency has a rate in `facts.RATES`), and the USA alone: the dollar is paid the world over, so leaving out the USA never leaves out USD (its `currency` is None) | `country`, `currency` |
| `home_region` | one of `facts.REGIONS` — `us`, `ca`, `eu`, `cis`, `asia`, `mena`, `latam`, `africa`, `oceania` — or `null`, the default: where the user lives, «🛂 Мой регион», whose screen says which region the border countries are in; a new profile starts with the first one's, since it is the person's and not a profile's | `only_from`: a post that takes performers from other regions alone is not theirs. With `null`, only a post that takes nobody but the USA's or Canada's (`users.ONE_COUNTRY`) whose country the user left out |
| `exclude_places` | keys of `texts.PLACES` — `telegram`, `reddit`, `hn`, `boards`, `linkedin`, `mail` (the forums) — the places left out, never every one this host reads | every place the post came from, its own and its reposts', as the bot names them (`telegram._places_of`): its platform, and LinkedIn apart from the forums' mail |

A choice is offered from one list in `core/users.py` — the budgets, the
salaries, the countries — the work formats from `facts.WORK_FORMATS`, and the
niches from the catalog (`core/niches.py`); a new one is a
line there, and every screen shows it.

**Setup.** `/start` greets a new user — what the bot does and where it reads
(`texts.READS`, said the same way in `/help`), that the first 5 days are a
free Plus trial (it starts at the first «Готово») and what comes after it —
Free and its limits, and what Plus costs a month — that setup
takes a minute and ends with the last day's matches — with one button, and
the other language's under it ([Languages](#languages-russian-and-english)). Then
three questions, a screen each, answered with buttons, the message edited in
place, «← Назад» on every one and the heading counting «Шаг 1 из 3» to «3 из
3» whatever is chosen: the section → the niche → its sub-niches, one tap
picking the section and the niche (another tap picks another), a niche
starting whole («✅ Все направления»; a tap on a sub-niche narrows it to that
one, taking the last one off makes it whole again). «Дальше» past a question
with nothing chosen is answered «Выбери раздел» (or «Выбери нишу») and stays
put.
Then the **summary**: what was chosen, then the filters as they stand — each
answered by its default, so nobody is asked about them; a threshold says
what it does to a post that names no money, «от $300 или не указан» or «от
$300, только если указан» — and «✅ Готово»
first, a button per filter under it, «← Назад» last. The shortest way from
`/start` to the first cards is seven taps. Nothing is sent before «Готово».

**The filters** are five screens, opened from the summary («← К проверке»
leads back to it) or, after setup, from the menu:

* **the budget** (with orders on): the lowest of `users.BUDGETS`, three
  buttons to a row and the one in force marked; the screen says that
  everything is counted in dollars and an hourly rate as a month of work
  («$20/час = $3 200»); under the thresholds «Без бюджета - присылать» and
  «Без бюджета - не присылать», a row each, the one in force marked;
* **the salary** a month (with vacancies on), the same way, with «Без
  зарплаты — присылать» and «… не присылать» — the screen says that nearly
  every LinkedIn listing names none, since hiding them hides those;
* **the work format** (with vacancies on), as a niche's sub-niches: «✅ Любой
  формат» until one is tapped, then only the ones marked, and taking the
  last one off is every format again. A vacancy that names no format comes
  either way, and the screen says so;
* **the countries and currencies** to leave out, none by default; a tap is
  answered by name («🚫 Россия и ₽ - больше не присылаю»), since it is the
  one screen where a tap takes something away;
* **the sources** («📡 Источники») to leave out, none by default, the same
  way («🚫 Reddit - больше не присылаю», «👽 Reddit - снова присылаю»): only
  the places this host reads and the user's plan gets (Reddit is on Pro and
  Team, which the screen says to the others: «👽 Reddit - на тарифах Pro и
  Team.»; `telegram._places`, from what each source
  says it reads, `registry.reads`: the mailbox brings the forums, and
  LinkedIn too unless `MAIL_LINKEDIN=0`), and the last one left is answered
  «Нужен хотя бы один источник - сначала верни другой». A button to leave
  out a place not read — from a screen drawn when it was — is answered as
  a stale one and saves nothing; putting one back always works. With one
  place read there is nothing to choose: no screen, no line in the summary
  or in the owner's `/user` and `/users`. And a user who keeps none of the
  places read — `SOURCES` shrank to what they left out, to one place or to
  several — is held to no place at all (`match.why_not`, given the places
  read), so a choice
  made when more were read cannot quietly end their feed. A platform
  switched off with `/off` is still read here, and still offered. A post
  reposted elsewhere comes from every place its copies did: a user who
  left out the first and keeps the repost's gets the card when the repost
  is folded in (`telegram.reposted`).

A user who leaves the setup and comes back — `/start`, `/settings`, any text
— gets the summary under «Продолжим: твой выбор сохранён» once the three
questions are answered, and the greeting before that.

**`/settings`** shows whether the feed is on («🟢 Лента включена», or in bold
«⏸ Лента на паузе - карточки не приходят», «⏹ Лента остановлена — ничего не
приходит»), the user's settings a line a part, each opening with the icon of
the button that changes it, the plan («💳 Тариф Plus до 25.11.2026»), and a
menu: «🗂 Разделы», «🧩 Ниши», «💰 Бюджет»
(with orders on), «💵 Зарплата» and «🏠 Формат работы» (with vacancies on),
«🌍 Страны», «🛂 Мой регион», «📡 Источники» (when this host reads more than one place),
then «➕ Новый профиль» and «💳 Тариф», then «📊 Статистика» — `/me`'s screen, in place — beside «🛟 Поддержка» —
`/support`'s screen, in place — then the other language («🌐 English»), a row of its own — and last, a row of its own, the switch: «⏸ Поставить на паузу», or «▶️ Включить ленту»
when the feed is paused or stopped. A part opens the same screen as the
setup, without the step number, and «Готово» — plain, since «✅» there marks
what is chosen — leads back to the menu: the only button under a part of one
screen, where «Назад» would lead to the same place; the niches have
«Направления →» beside it, and each sub-niche screen «Назад» and «Дальше».
Every tap is saved at once. A niche taken off while narrowed to some of its
sub-niches loses that choice — put back, it starts whole — and the tap says
so («ниша выключена, выбор направлений сброшен», `texts.niche_off_toast`).
A tap on the section or the niche picks it, so a profile always has one of
each (a profile kept from before profiles, with several marked, loses the
one tapped, as it did then); a section picked says which filters came to the menu and which left
it with the other one («Раздел: 💼 Вакансии. В настройках теперь есть: …»).
With several profiles the menu lists them instead of the parts, and each
opens a screen of its own ([billing.md](billing.md#profiles)).

**No answer is a dead end.** Under every answer to a command or to a line of
text a set-up user gets «⚙️ Настройки» (`account.shortcuts`), with «▶️
Включить ленту» above it when the feed is off; one who has not set up gets
«🚀 Настроить ленту». When the feed is off, the answer says so first — the
menu, `/me` and the answer to free text alike — in the same words everywhere
(`texts.status`, `texts.feed_state`), and a stop wins over a pause. The
answer to free text opens with the state when the feed is on too («🟢 Лента
включена — новое пришлю, как только найду»): what people write there is
«а где заказы?», and that line is the answer.

**Buttons survive a restart.** Callback data is `u:<w|e>[.<profile>]:<verb>:<args>`
— `w` the setup, `e` a part opened from the menu, and the profile's id when
it is not the first — at most about 40 bytes against
Telegram's 64, and like the card's buttons it carries what it offers (`sec:
order:1`, `sub:dev:bots:0`, `go:mkt`), not a toggle. No walk lives in memory:
a tap on a screen drawn before a restart does what it says, or, when that no
longer applies — a sub-niche of a niche since turned off, the budget with
orders off, the salary with vacancies off — brings up the screen that does. A setup screen tapped after
setup acts as the part of the settings it is. Data this version cannot read,
and a button that only leads to a filter the user no longer has, is
answered «Эта кнопка больше не работает» and the user's current screen. Every
tap is answered, so none spins, and a tap that leaves the screen reading as
it did always says why. A toast is one line with no full stop; what has to
be read — a card too old to mark, the ban — is a window to close. So is
answered whatever is written in the DM that no
command takes — free text, a sticker, a mistyped command (`account.unknown`, on
the last router, after every command): before setup it gets the greeting or
the summary, as `/settings` would; after, «Я понимаю только кнопки и команды
из меню» (or «Такой команды у меня нет») and where `/settings`, `/me` and
`/help` are, under the feed's state, on or off. In a
group nothing is answered but a command, with «Это работает в личке».

**States.** A user gets cards when they have finished setup and are not
paused, stopped, banned or unreachable (`User.gets_cards`,
`store.active_users`):

* `set_up` — «Готово» was pressed once. Until then nothing is sent.
* `paused` — `/pause` or the menu's button; `/resume` or the button undoes
  it. No cards, and none of what is found meanwhile comes afterwards —
  `/pause`'s answer and `/help` say so; a broadcast still comes.
* `stopped` — `/stop`; the settings stay and nothing comes, a broadcast
  included. `/resume` and «▶️ Включить ленту» undo it and a pause with it;
  `/start` undoes it and shows the menu, still paused if it was, and says
  so; so does a payment for their own plan, and a group's turns it into a
  pause ([billing.md](billing.md#paying)).
  A stop is the stronger of the two: every screen calls a user who is
  both stopped, and a pause asked for under a stop is refused with that.
  `/stop` before the setup is finished is answered with the way back,
  `/start`.
* `banned` — every button, cards' included, gets «Доступ к боту закрыт.» in
  a window, and everything written in the DM the same line with whom to
  write to if it is a mistake (the support team); nothing in a
  group; no cards and no broadcast. Set by `/ban` (`store.ban`). An admin is
  never turned away, and `/ban` refuses one.
* `reachable` — false once Telegram refuses a message because the user
  blocked the bot: nothing more is sent, and it is counted as
  `user:unreachable` (see [stats.md](stats.md)) rather than alerted. Their
  next command or tap in the DM sets it back; a «Беру» in a group does not,
  since it proves nothing of the DM (`store.seen_user`'s `in_dm`).

Every message and tap from a user also updates when they were last active
(`account.Gate`, ahead of every handler, which is where the ban is enforced),
and writes a `used` row for the day in their own numbers, once a day — what
"active" counts in `/users` and `/stats` besides the cards.

**The pace.** Ahead of the gate, `account.pace` keeps one person's DM from
tying up the bot: every command and tap is answered at once, on the one loop
that also sends the cards, and the answers share Telegram's ~30 messages a
second with the outbox. A person has 30 messages and taps at once
(`account.PACE_BURST`), refilled at one a second (`PACE_RATE`); past that
they are told once «Слишком много сообщений и нажатий подряд…» (a toast for
a tap, `texts.TOO_FAST`), and nothing of theirs is handled for half a
minute (`PACE_REST`) — no answer, no refusal to a banned user, a tap's
spinner left to time out — then all is answered again. The numbers are
there so that nobody tapping through the settings ever meets them. Admins
are never held, and a group's chat is not paced; the counts live in memory
only, forgotten once a person has their whole burst back, and a restart
starts everyone afresh.

**Plans.** Each user has one — `free`, `plus` or `pro` — and a new user
gets `plus` for 5 days at the first «Готово». What a plan allows — how many
profiles, whether the filters, how late and how many cards a day — is
decided by `users.allows(plan)` and nowhere else; the screens and the
queue follow it, and nothing outside `users.py` reads a plan's name. Plans,
prices, the trial, paying and a plan's end are in [billing.md](billing.md).

**The old feed's subscribers** (the `subscribers` table, before there were
settings) are carried into `users` at every start — a row already there is
left as it is, and `subscribers` itself is never written or dropped, but for
the row of a person erased with `/forget`, which would bring them back — marked
`legacy`, not set up, and so sent nothing. Each is sent one invitation to set
up, with the same button as the greeting: at startup it is queued in the
outbox at `OUTBOX_BULK` (batch `invite`), in the transaction that marks each
of them invited (`store.invite_queue`, `users.invited`), so neither a
restart nor a second start sends it twice, and it goes at the outbox's pace,
after the cards, tried again and counted like any other message there. A
legacy user who came back on their own first is not invited, and one who
set up before their turn came is skipped; under `DRY_RUN` nobody is
invited, and nobody is marked.

**Who gets which card** is decided in one place, `telegram._readers`:
every user who gets cards and whose settings the post matches, by
`core/match.py` — the filters are in [Who gets a
post](pipeline.md#who-gets-a-post).

**The first cards.** Once a user presses «Готово» (`account.after_setup`,
`telegram._sample`), they are sent the newest five posts of the last 24
hours that match their settings, oldest first, under one message: how many
— «Вот 5 самых свежих карточек под твои настройки — всего за последние сутки
их было 7» when the day had more — and what the two buttons under a card are
for, said once, here. With none, a line saying so with «⚙️ Настройки» under
it: that it is no fault and new ones will come, and — when their own filters
hid some — how many, since loosening those is the way to more; otherwise, to
loosen the filters or pick other areas if it stays quiet — never «add
niches», which takes a second profile and so Pro. A post they have or are owed
already, or whose author is blocked, is left out. It goes through the
outbox, a batch of its own, so it takes turns with the orders coming in;
under `DRY_RUN` it is logged.

**How a card gets there: the outbox.** Telegram takes about thirty messages
a second from a bot and one a second in any one chat; a card that matches
five hundred users is five hundred messages. So `deliver` sends nothing
itself: it writes one row per user into the `outbox` table, in one
transaction, and `delivery/outbox.py` sends them:

* at most `SEND_RATE` (25) messages in any second, evenly spaced, and never
  two in one chat less than a second apart — in a group's chat, less than
  `outbox.PER_GROUP` (3 s) apart, since Telegram takes about twenty a minute
  in a group;
* cards before anything else — a broadcast is queued at `OUTBOX_BULK` and
  goes in the room the cards leave — and the orders take turns: the first
  card of each order queued, then the second of each, so an order that comes
  in while another's five hundred are going starts at once. What is read off
  the queue at a time holds one row per chat, that chat's own next, and is
  read again whenever none of it can go yet: every order lists its readers
  in the same order, so a page of every order's first turns would be a few
  chats owed many cards each, and a backlog of a hundred orders would go at a
  few messages a second instead of `SEND_RATE`;
* each card drawn when its turn comes, for its reader, with every link the
  order has by then; written down in `deliveries` and the reader's own
  numbers in the transaction that takes it off the queue. A restart sends
  what is left: a card is owed once per chat and never to a chat that has it,
  so nothing is lost. A card stays queued while its request is in the air —
  from the send until Telegram's answer is written down, typically a fifth
  of a second — and one cut off in the air is sent again by the next start,
  since Telegram may have taken it. A stop — systemd's SIGTERM on a deploy or
  a restart, Ctrl+C — is graceful (`__main__.serve`): the bot stops polling
  at once, so no update is fetched (and confirmed to Telegram) that the end
  of the process would cut off, and the taps and commands fetched before get
  `__main__.ANSWER_GRACE` (5 s) to be answered; the sender takes no new row
  and waits up to `outbox.STOP_GRACE` (10 s) for the requests in the air to
  come back and be written down; and the bot's session is closed only after
  both, inside the unit's `TimeoutStopSec=30`, so a deploy sends nothing
  twice. (aiogram's own stop closed the session at once and cut off the
  cards in the air, which then went again after the start.) What is still in the
  air after that — Telegram hanging — and everything in the air when the
  process dies outright (a crash, SIGKILL, the machine) is sent again: at
  `SEND_RATE` that is typically two to eight cards, at most `2 × SEND_RATE`
  (the cap on requests in the air). A database that refuses to write a
  message down after Telegram took it — a full disk, a read-only remount, a
  lock held past its timeout — does not make it go again: the sender keeps
  the row aside, sends nothing new while the database takes no writes, and
  tries only the write again, after 1 s, 5 s, 30 s and then every minute
  (`outbox.WRITE_AGAIN`); the admins are told once each time it starts
  («База не принимает запись»). A row still kept aside at a stop is sent
  again by the next start, like one cut off in the air;
* "retry after N seconds" stops every send for N seconds and the message
  waits, no try counted — except a group's own, which holds only that
  group's chat, so one busy group does not stop everyone's cards. A reader who blocked the bot is marked unreachable
  at the first refusal and whatever was owed to them is dropped
  (`delivery:skipped`), as is a card whose author was blocked since, or
  one owed to someone who paused, stopped or was banned since, or whose
  settings it no longer matches — a card is
  matched again when its turn comes (`match.wants`), so one who narrowed
  their settings is not sent what was queued under the old ones — and a
  broadcast owed to someone who stopped, was banned or blocked the bot
  since. A request Telegram rejects as such — a card it cannot
  parse — is given up on at once; anything else, the network or Telegram's
  own 5xx, is tried again after 5 s, 30 s, 2 min, 10 min and 30 min, then
  given up on. A card given up on stays in the outbox marked `lost`,
  counted `undelivered` under its order's feed and `delivery:lost` for the
  day, and the admins are told once per order — the first lost row of an
  order is what says so (`store.outbox_lost`), so a restart does not tell it
  twice. This alert and «База не принимает запись» are each told once and
  never again, so one that reached no admin would be the loss told to
  nobody: it is kept, oldest first, and tried again until an admin got
  it, by the keeper the sources use (`notify.Owed`, below), which tries
  the bot's again by itself — in memory, as the sources keep theirs, so a
  restart forgets it and the log has it whole.
  `/last` shows it on the order. A broadcast's losses are in its
  report, not alerted. A group's chat answers for itself
  (`telegram._post_to`): one the bot was removed from, or may not write in,
  is marked so at the first refusal, its owner told and what was queued for
  it dropped, as a person who blocked the bot is; one Telegram made a
  supergroup is moved to its new id and the card sent there.

Under `DRY_RUN` nothing is queued: `deliver` logs the card, a broadcast is
logged, and a row queued before is logged and dropped when its turn comes.
Everything sent to many users goes through the outbox: cards, the first
cards after setup, a broadcast and the old subscribers' invitation. The
commands' answers, alerts, `/last`, the daily recap and a broadcast's report
do not: they go to one chat, or to the admins, who are a handful. An alert
says whether at least one admin got it (`alert`, the core's `notify.alert`)
and never raises; one that reached nobody — Telegram down, every admin's chat
refusing it — is logged whole, and what owes the admins a loss keeps it
until one did, in one keeper, `notify.Owed`: each source's, sent again with
a later read (Reddit's built again out of its `reddit_lost` rows after a
restart, which forgets the keeper), and the bot's, a card given up on, the
database refusing writes or cards with nowhere to go, which tries again by
itself (above). An alert is let go only once an admin got it: a send cut
off half-way, a source switched off or the process stopping, leaves it
owed. What is kept is tried again less often the longer no admin can be
reached — an admin who never opened the bot, or blocked it, can be out of
reach for days: after 1, 2, 5, 10 and 30 minutes, then every hour
(`notify.AGAIN`), from the start again once everything owed got through;
a new alert is tried at once all the same. A keeper holds at most ten
(`notify.KEPT`): an outage longer than the outbox's backoff gives up on every
card due, each with an alert of its own, and the admins got dozens of
«Не доставлено» in a row once Telegram was back. Past ten, an alert is
logged whole and counted, and once the ten got through one more message
says how many more there were and that they are in the log. Each try that
reaches nobody is one line in the log, with why for each admin and no
traceback, and the alert whole only the first time. Only what an admin may
yet get is kept: a text
Telegram refuses as written — over 4096 characters, as the mailbox's list of
DKIM signers of a busy day, or HTML it cannot parse — would be refused on
every try and hold every alert kept behind it, so it goes at once as escaped
plain text, in as many messages as it takes, with its links written out; one
Telegram takes in no form is logged whole and dropped. A chat Telegram
refuses or knows nothing of («chat not found») is an admin out of reach, not
a text refused: what reached nobody that way is kept.

`/last` marks, under each card's tags, where it went: «📤 получили N · в
очереди M · ⚠️ не доставлено K» — a Team group counted as one reader — or
«📭 Никому не подошло» for a card no user's settings asked for. A doubtful card and one with no niche say instead
why they went to nobody.

`/add` and `/remove` go to whichever source the argument belongs to: `r/…`,
`/r/…`, a reddit URL or a `reddit:` key is Reddit's, anything else is a
Telegram chat. The mailbox has no commands — its forums are rules for reading
their letters, which live in code, not names — and a bare `/add` says so.

A pasted list goes to `/add` in one go: each reference is added in turn,
`ADD_GAP` (5s) apart so a dozen lookups or joins do not land in the same second,
and the answers come back as one report, a reference that failed included. A
reference whose source answered "not now" — Monid not answering the check of a subreddit, the
Telegram reader reconnecting — is tried again before the list moves on
(`ADD_TRIES`, pauses of `ADD_RETRY_GAP` 30s and then 60s), so a report comes
back later but with nothing left to re-type by hand. The report arrives ten references at a time: a hundred subreddits take
ten minutes, and a restart in the middle would otherwise take the whole report with
it, and a part that cannot be sent does not stop the references after it.
Pasting the list again after a restart is cheap — what is already on it answers
"уже в списке" without a request. Once one reference
used up its tries the trouble is lasting, and the ones after it get a single try
each until one of them goes through.

A non-admin running an admin command gets told so. It used to be a bare
`return`, which from the other side is indistinguishable from a typo.

## Languages: Russian and English

The bot speaks two languages and each user reads one: `users.lang`, `ru` or
`en` (`core/users.py`, `DEFAULT_LANG`). A new user is first written to in the
language their Telegram is in (`account.speaks`): Russian for `ru`, `uk`,
`be`, `kk` and when Telegram does not say, English for every other. Whoever
was a user before there were two stays in Russian. The other language is one
tap away, on a button named in that language — «🌐 English», «🌐 Русский» —
under the greeting and in `/settings` (`u:<w|e>:lang:<code>`): the tap is
answered, and its screen redrawn, in the new language, and the chat's command
menu is published in it (`telegram._menu_of`, a menu of that chat's own; also
on `/start`, which is where a command added since reaches it).

**The words.** `delivery/texts.py` is the Russian and `delivery/texts_en.py`
the English: the same names with the same signatures, for everything a user
reads. No caller names a language. It reads `texts.NAME`, and the module
answers from `texts_en.py` when the language in use is English and that file
has the name, from itself otherwise (`texts._Texts`) — so the owner's view,
the alerts and the admins' commands are Russian whatever language an admin
reads the rest in. Niches and countries are named in English by
`texts_en.NICHE_NAMES` and `MARKET_NAMES`, by their catalog keys.

**Whose language.** `texts.use(lang)` says it. The dispatcher's outer
middleware does for every update: the language of whoever wrote or tapped, a
group's for someone there the bot does not know, the guess for a stranger.
What is written for somebody else says it where it is drawn: a card for its
viewer (`telegram._card`), and the notices of a plan paid, ending or ended, of
the day's cards used up and of the bot's place in a group for their reader. A
group reads its owner's language.

**What stage 2 wrote.** A card's title, description, red flags and pay as
written are stage 2's words, not the bot's, and it writes each of them twice
in the one answer: in Russian, and in English under the same key and `_en`
(`llm.WRITTEN`; [pipeline.md](pipeline.md#the-two-gates)). `telegram.render`
draws the English for a reader in English (`_in_language`) wherever it came,
and the Russian wherever there is no English to draw: an order stored before
stage 2 wrote it, or an answer that left a key out. An English pay never
stands in for a Russian one `facts.read` found nothing in, and a card made of
the post's own text (`pipeline._from_text`) is that text in either language. The post's own words are quoted as
posted, in either language, and a feed's title is the owner's.

`tests/test_lang.py` holds the two files together: every worded name of
`texts.py` outside the owner's sections is in `texts_en.py` with the same
shape, no Russian is left in it, every catalog key has an English name, and
the walk through every screen ([operations.md](operations.md#the-screens-all-of-them))
is made once more in English and held to the rules that are not about
Russian words. A new text is written in both files.

## The owner's view

The admins run the product from the same chat: who the users are, a ban, an
erasure, a plan, a broadcast. Every command here is admin-only — a user is told «Эта
команда только для админов» — and is in the admins' menu and `/help` only.
Their words are in `texts.py` with the users' screens, since they name users
and settings the same way.

**`/users`** — as they are now: how many users there are, how many finished
setup and how many did not; whose feed is on (`active_users`), and each
other state on its own (paused, stopped, unreachable, banned — one user can
be in two). Over time: how many joined today and in the last 7 days (and of
those, how many have set up), and over the last 7 days two numbers that are
not added together — how many **were sent a card** (`user_days`, `cards`)
and how many **came to the bot themselves**, wrote or tapped (`used`): a
card arriving is the bot's doing, not the user's. Then how the users whose
feed is on spread over the sections and the niches, from their settings, and
how they set their filters — how many chose each budget and each salary and
how many hide what names none, the work formats, the countries and the
sources left out, how many said they live in each region, only the lines that
have a number; then the ten newest, with name and
@username, the `/user_<id>` that opens them, when they joined and where they
stand — in the words and under the icons their own menu uses («🟢 лента
включена», «⏸ на паузе»,
«⏹ лента остановлена», «⏳ лента не настроена», «📵 бот заблокирован», «🚫 в
бане»). The Team groups are a line of their own under the users' states,
when there are any (`store.group_counts`, `texts.groups_line`): how many,
whose feed goes there, the ones the bot was removed from or may not write in,
the ones paid for and not added yet, and over the week the cards sent into
them and the «Беру» taken — a group is not a user and is in none of the
users' numbers.

**`/users тихие`** lists the users whose feed is on, was on a week ago and
brought no card in the seven days since (`store.quiet_users`) — always the
last seven days, whatever the report that counts them covers — the longest
here first, thirty at most and a count of the rest: settings narrower than
what is posted. `/user` on one of them shows what their filters kept back.
**`/users топ`** lists the ten who pressed «Отписал» most this week, then
by the cards each was sent (`store.top_users`), and says so when nobody
pressed it and the list is by cards alone. Anything else after `/users`
gets the usage.

**`/user <id|@username>`** (or `/user_<id>`, the tap from `/users`) — one
user, found by id or by username in any case (two who held one username in
turn: the one active last): their name and id, state — and, for one who has
not finished the setup, the last step they saw («Настройка не закончена:
последний шаг — «ниши»», `users.reached`; no verdict, they may be on that
screen now) — plan and where it came from, admin or carried over from the
old feed, when they
joined and were last active, the Team groups they pay for — each with its
title, chat id, plan, end and state, the chat id being what `/plan` takes for
a group — their last five invoices («Счета», `store.invoices`): number, plan
and term, sum — and the group, for Team — status, with the provider's word
on one closed unpaid, and when it was opened, and how many there are in all
when there are more. Where the plan came from (`store.plan_source`) is
«пробный», «оплачен, счёт #N» — the last invoice for their own plan paid
since they came — or «выдан через /plan»: `/plan` keeps the end it set
(`users.given`), and a plan whose end is still that one, or that has none,
was given; a payment moves the end, and a `/plan` after it sets its own. A
plan given before `given` was kept reads as given, or as the trial if it is
Plus. Then their settings as their own summary shows
them, and the numbers `/me` shows them — cards and «Отписал» for today, the
last 7 and 30 days and in all, the week by section, niche and place. Under
them, how the last 7 days' posts stand against their settings as they are
now («Посты за 7 дней против нынешних настроек», `texts.reach_line`): how many
would have reached them, how many are
not their section or niche, how many their filters turned away — with the
filters' own lines, as `/me` has them, and how many came from Reddit, which
their plan leaves out. It is the first thing to look at
when someone says nothing comes. A user with no feed yet has no numbers.

**`/invoice <number>`** — one invoice whole, by the number the invoice
screen, «Счёт истёк», «тариф сам не включился» and `/paysupport` tell the
payer to name to support (`17`, `#17` and `№17` alike): the payer, with the
`/user_<id>` that opens them, or their id alone once erased; plan, term and
sum, and for Team the group and its chat id; the status, the provider's last
word on it, when it was opened and when paid or closed; and what Heleket's
cabinet finds it by — the order id (`tgparser-<number>-<unix time>`) and the
uuid, or that the uuid was never written down and the order id is what the
provider knows it by; for one in Telegram Stars, its payload and Telegram's
id of the payment, and `/refund <number>` while Stars are on it not given
back. Never the link
to the payment page, which can show the
payer's wallet. It is how "I paid, №17, nothing happened" is answered
without a shell on the server.

**`/ban` and `/unban`** call `store.ban`. A ban also drops whatever was
queued for them at once (`delivery:skipped`), so the queue `/status` shows is
what will go; a row the sender already holds is skipped when its turn comes.
An unban gives the bot back to them and cards from the next order on; what was
dropped stays dropped. An admin cannot be banned: the gate lets admins through
anyway, and the answer says so. A ban closes their open invoices too, and a
payment of theirs that comes all the same buys nothing and is the admins' to
return ([billing.md](billing.md#a-banned-payer)).

**`/forget <id|@username>`** erases one person's data on their request
(`store.forget`: what goes and what stays is in [Personal
data](#personal-data-and-a-request-to-erase-it)). It first shows what the store keeps of them
(`store.footprint`) — what goes, with counts, and what stays — under «🗑
Стереть» and «Отмена». A plan running is named among what goes, with its
end and where it came from, as `/user` says it («оплачен, счёт #N»): a paid
term lives in the person's record and goes with it, and someone who comes
back starts as a new user. The payments that stay are counted, paid and
open. The buttons are `forget:<id>:1:<stamp>` and `forget:<id>:0`: what
each does is on it, and «Стереть» carries 8 hex characters of a hash of
what the preview showed that must still hold — when the person came (a
record made again after an erasure is another), their plan and its end,
their payments, paid and open, their groups and the ban. The tap reads the
store again and erases only while that stamp holds: a preview left untapped
while the person came back, paid or was banned erases nothing and says to
look again with `/forget`, as does a button of before the stamp. The counts
that move with every card — numbers, marks, cards, the queue — are not in
it, so a card arriving meanwhile is no reason to ask again. A second tap
erases nothing twice. The tap replaces
the confirmation with what was done, by the id alone, so the admin's chat keeps
no name either; the log line has the counts and the admin, and nothing of who
it was. By id it also finds someone who never pressed `/start` — a group's
member who pressed «Беру». An admin is refused: their rows are the team's work.

**`/promo`** — the promo codes, the newest first: percent, until when, how long
is left, how many places of how many are taken. `/promo XMAS50 50 100
31.12.2026 23:59` makes one: 50% off for a hundred people until that minute, by
the bot's clock (`RECAP_TZ`, Moscow's unless set), which the answer repeats
with the time left. The same word again changes its terms and keeps count of
who has spent it; `/promo XMAS50 стоп` ends it now. What a code does for its
user is in [billing.md](billing.md).

**`/plan <id|@username> [plan] [days]`** shows a user's plan and when it
ends, or sets it to one of `users.plans()` — for `days` (1 to 3650), or with
no end; the default plan never has one. Any other name is refused with the
list. The team's own users want `/plan <id> pro`: they were set up before
plans, so no trial came to them, and the default plan holds their cards two
hours and stops at three a day. A group's plan is `/plan <chat id> team
[days]`, by the negative chat id `/user` of its owner shows; a group's plan
goes to a group only and a person's to a person, and the default plan to a
group stops its feed. Whoever is given a plan is told of it, in their
language.

**`/broadcast <text>`** — the text after the command, its bold, italics and
links kept (`Message.html_text`), up to 3800 characters. It is stored as a
draft in `broadcasts` and shown back as it will arrive, under a line saying
how many will get it, with «📣 Отправить» and «Отмена» (`bc:<id>:1` and
`bc:<id>:0`: the text is in the table, so a tap after a restart finds it).
«Отправить» queues it for everyone who takes messages
(`store.audience`, `User.takes_messages`: every user who has not stopped the
bot, been banned or blocked it — paused and not yet set up included) in the
transaction that marks it sent, so a second tap or a tap on an old preview
queues nothing twice. It goes through the outbox at `OUTBOX_BULK`: order
cards always go first and the broadcast in the room they leave, at
Telegram's pace; a reader who stopped, was banned or blocked the bot since is
skipped when their turn comes. The outbox counts each row in its broadcast as
it leaves — sent, skipped, given up on — and when the last has left, the
admin who sent it gets the report: «Доставлено N из M», what was not
delivered and what was skipped. A message Telegram took while the database
refused to write it down leaves when the sender writes it down at last, and
the last one of a broadcast reports it then, with nothing else to send. The
broadcast is marked done only once the report went
(`store.broadcast_reported`): one the network or Telegram failed is tried
again a minute later (`REPORT_AGAIN`), or at the next start, and a failing
report never stops the outbox. `/status` shows a broadcast
going out. Under `DRY_RUN` nothing is queued and the text is logged.

### Personal data and a request to erase it

What the bot keeps about the people who use it, and what `/forget` does
with each:

| What | Where | Kept | `/forget` |
|---|---|---|---|
| Telegram id, name, @username, language, when they came and were last active, the flags, the plan | `users` | until erased | goes; a banned person keeps a bare row (below) |
| Settings | `profiles` (`users.settings` from before profiles) | until erased | goes |
| Their own numbers, a row a day and kind | `user_days` | never pruned | goes |
| «Отписал», the cards sent and owed to them | `marks`, `deliveries`, `outbox` | with the order, a week | goes; what was owed is counted `delivery:skipped` |
| «Беру» in a group, with the name the card shows | `takes` | with the order | let go: the card is free again there, and the group's `took` loses it |
| The Team groups they pay for: chat id, title, link, plan, and under the chat id its settings, numbers and cards | `groups`, `profiles`, `user_days`, `deliveries`, `outbox`, `takes` | until erased | a group that no longer runs, or was never added, goes with them; one whose feed runs stops the erasure |
| Payments: plan, term, sum (and in Stars), invoice number and link, the provider's status, Telegram's id of a payment in Stars | `payments` | for the accounts | kept under the id; the link to the provider's page, which can show the payer's wallet, goes, and an open invoice is closed `expired` |
| The old feed's subscribers | `subscribers` | until erased | their row goes; every start reads the table into `users` again |
| Log lines with their id | memory (300 lines), journald | until a restart; journald's own retention | not touched |

**A request to erase**, from whatever channel — support, a message — is
an admin's `/forget <id>`: read what goes, tap «Стереть». It is one
transaction, and nothing of anyone else's changes: the orders and the claim
ledger, the other readers' cards and marks, and the counters of `/stats`,
which hold no name ([stats.md](stats.md) says what changes in the numbers).
A card in the air at that moment is not written down as theirs. Their
payments stay for the accounts ([billing.md](billing.md#the-admins)).

* **A banned person stays banned.** The ban is a row of `users`, and with
  none their next `/start` would make a new user, with a new trial: their
  row keeps the id, the ban, when they came, the plan, the language and the
  flags — `set_up` among them, so no trial comes again — and loses the name,
  @username, settings and the last visit.
  What they write afterwards is written down as anyone's is.
* **A Team group whose feed runs** — on Team and bound to a chat — is read
  by other people, and the erasure is refused, naming the group and the
  `/plan <chat id> free` that ends it. Tell the person their group's feed
  stops, end it, and `/forget` again.
* **Not touched:** what a person posted in a chat the bot reads is not their
  use of the bot. It is in the orders (a week), the journal (`JOURNAL_DAYS`)
  and, if blocked, `blocked`; and the cards in their own chat are theirs to
  delete.

Whether a user may erase themselves, and how long anything is kept once
unused, is the owner's to decide (R12-004); `/stop` erases nothing.

## Is it running

`/status` is the command that replaces ssh for the usual questions. Like
`/llm`, `/list`, `/blocked`, `/mail` and `/help` it is a rich message
(`sendRichMessage` with rich HTML): headings, lists whose lines keep their
indent when they wrap on a phone, a collapsed block for what changes once a
month. On top, highlighted, `DRY_RUN` and any secret that is not set — the two
settings that look exactly like a quiet day — and every source switched off
with `/off`, which, forgotten, is one quiet feed for ever. Then:

* one line per source — 🟢 running, 🔴 crashed and not back yet, 🟡 never
  reported a cycle, ⏸ switched off with `/off` (when and by whom, how long
  ago it last read, and `/on`, in place of everything below, which is about
  reading) — with how long ago its last successful cycle was and,
  under it, how many times it has been restarted and how long it has been up
  since (only once it has been: before that it is the process's uptime), and
  the last error. Then, what the source says about itself: Reddit why it
  is not read, when it is not (no money, no key, the day's budget), how many
  subreddits it reads at which pace, how late posts came over the last day,
  today's reads, calls and new posts, what they cost of the budget and
  Monid's balance ([reddit.md](reddit.md#in-the-bot)); Hacker News
  whether this month's thread was found for each of `HN_THREADS` (⚠️ from the
  5th when it was not) and today's polls and new posts; the job boards
  which of `BOARDS` read and which do not, listings lost today, and today's
  polls and new listings; the mailbox when
  the last letter came, how long the last topic took from the forum's outbox to
  a card, and today's cycles. What is wrong — posts lost, the listing read
  only up to too long ago, failed polls or cycles with their errors by kind —
  comes first, a line each, marked ⚠️, and only when it happened;
* process uptime and pipeline queue depth;
* per model chain — roles on the same chain share it — how many of its models
  answer: 🟢 all of them, 🟡 some, 🔴 only the paid reserve or none; then every
  model that is not answering, once, with what is wrong: 🟡 failing, ⏸ paused
  (calls go to the next one) or ⛔ gone until someone fixes the key or
  `MODEL_*`. The chains model by model are `/llm`'s;
* how many users there are and how many get cards, with a warning when
  none does;
* the outbox: how many messages are waiting to be sent, the cards and the
  broadcast's among them and how long the oldest has waited, and how many
  were given up on (⚠️ не доставлено) or dropped for a reader who no longer
  gets them today; and a broadcast going out, with how many it has reached;
* collapsed, the configuration that decides what you see: `SOURCES`, `DRY_RUN` (a bot that
  works perfectly and sends nothing looks exactly like a quiet day), drop
  reasons, recap hour, and whether each secret is set — the bot
  token and every provider key a chain uses — never its value.

`/llm [days]` is the same about the models, in full: each chain model by
model under its short name (`kimi-k3 · nim`), the reserve marked, and whether
it was switched out of JSON mode; then, once per model however many chains it
is in, the ones with something wrong, under the whole link `MODEL_*` takes:
when a paused one is asked again and when its provider said its limit resets,
its failures in a row and the last error; then a table of who answered how
much over the period, with the tokens and the reserve's share; then,
collapsed, each provider in use with its URL, whether its key is set and its
timeout.

The heartbeat behind it is `registry.beat(name)`, called at the end of a cycle
the source already runs: the reddit poll, the HN poll, a job board's read,
the mailbox cycle, the Telegram poll and sweep loops. No extra request to anyone, and no change to any interval.
`registry.supervise` records the crashes and, after two in a row, alerts the
admins directly — otherwise `/status` only answers when somebody thinks to ask,
and nobody asks until the orders have already stopped. A run counts as
recovered only when it lasted a minute *and* got a clean cycle in: a polling
source waits out its interval before its first request, so one that fails that
request every time used to look long-lived, and was never alerted about.

The state is in memory: "restarts since this process started" is the number an
operator wants, and it means nothing across a restart of the service anyway.

### Switching a platform off

`SOURCES` in `.env` decides which platforms a host *can* read, and changing it
is a deploy. `/off reddit` stops reading one now, and `/on reddit` reads it
again — for a platform that floods the feed, one whose site is down for a
day, or one whose credentials are being replaced. The switch is the
`sources_off` table (`store.switch_source`), so a restart or a deploy leaves
it as it was left; a second `/off` keeps who switched it off first, and when.
Only a platform this host reads can be switched: one missing from `SOURCES`
is answered that it is `.env`'s, not the command's.

`registry.switch` writes it down and wakes the source's supervisor, which
cancels the source's `run` at once — the way the process stopping does, so
the source closes what it opened (Telegram disconnects its client, or the
live chats' updates would keep coming) and its cursors stay where the sink
had the posts. That is not a crash: nothing is counted under restarts and
nobody is alerted. While it is off nothing starts it, and a source switched
off before a restart is not started by it. `/on` starts it again from its
cursors, as after a restart: it reads what was posted meanwhile as far as
the platform gives it — Telegram from each chat's cursor (a live chat in
full before its updates are taken), the mailbox from its uid, Reddit, HN and
the boards within their `*_MAX_AGE`; Reddit and HN count and alert what is
past it, as after an outage. A switch during a crash's backoff ends the wait
at once.

Everything else stays: the feeds in `/list` (headed «⏸ выключен»), their
numbers in `/stats`, and what was read before `/off`, which still goes
through the pipeline to its cards. `/add` to a platform that is off adds and
says so under its answer; Telegram's needs the reader connected to check the
chat, so it says that it cannot while Telegram is off, rather than trying
again for minutes.

`/logs [service] [n]` reads a ring buffer of the last 300 records, installed by
`logs.setup()` next to stdout. Logger names are already per service, so the
filter is the name: `/logs reddit`, `/logs mail`, `/logs pipeline`, `/logs llm`.
Tracebacks are collapsed to one line each — the exception type and message,
which is what identifies the failure; the frames stay in journald.

Every source writes the same shape, so the tail reads the same whichever one
wrote it: **the logger name is the prefix** and the message never repeats it;
**one summary line per cycle with counts** (`5 new of 100 fetched`, `12
letter(s): 9 reply, 2 sent, 1 self_promo`) and only when the cycle found
something, because "alive but quiet" is what `/status` answers; **one line per
delivered order**, with its id, feed and tier; and **a warning names what to
change** — the setting, the feed or the command that fixes it. Nothing carries a
token, a session or a letter's body. The rules are in `core/logs.py`, next to
the buffer they keep readable.

Between them the log answers the three questions `/status` cannot: what stage 2
threw a message away for, what it kept and filed as an order, and whether the
card reached anybody at all — a card that reaches no user says so, and
names `/start`.

`/mail [n]` prints the mailbox reader's own journal (`mail_log`): the topic
title — or what the letter was rejected as — then time, forum and sender. It reads
the database and never the mailbox — a command that opened its own IMAP
connection would add logins and fetches outside the schedule, and `imaplib` is
not thread-safe next to the poll loop. Only letters from a watched forum are
journalled, and the table is capped at the last 200 rows: letters are personal
data, and this is a recent-history view rather than an archive.

Cards can also be brought back: `/last [n]` redraws the newest orders still in
the database, with their buttons and the admin's own «Отписал», so a card that
scrolled out of a busy feed does not have to be hunted for in the chat history.
A doubtful card (tier B), which is stored and sent to nobody, is among them,
marked `🤔 Спорное — подписчикам не уходит` with why; so is an order an older
version's filter kept from every chat, marked `🙈 Не доставлено`. A button an older version drew on a card still in
a chat answers «Эта кнопка больше не работает» instead of spinning, and the
next redraw of the card takes it away. The «📄 Текст» link such a card carries,
a `/start text_…` into the bot, is answered that it no longer works, and
makes nobody a user: whoever tapped it wanted one message, not a feed.

## Team: a feed into a group

A Team plan's feed goes into a Telegram group instead of a DM: bought by the
group's owner (see [billing.md](billing.md#team-a-groups-plan)), bound to
its chat by the link the payment gives, set up from the owner's DM.
`delivery/groups.py` is the group's side of the bot, on a router of its own
that `telegram.py` includes before `account.py`'s.

**Binding.** The link is `t.me/<bot>?startgroup=<token>`; Telegram adds the
bot to the group the owner picks and sends `/start <token>` there.
`store.group_bind` binds the chat in one transaction: the token is used up,
the owner's first profile is copied as the group's, so cards start at once,
and the owner is told. The group is told what «Беру» is and who sets the
feed up. Added without a link — by hand, or by one used up — the bot says
how a feed is connected (`/tariff` → «Team для группы» in the DM) and nothing
else; with no `/start` at all, it says so `groups.GREET_AFTER` (5 s) after
being added, unless the link's `/start` bound the chat meanwhile. A link
used in the chat of a group whose Team ended renews that group — its
profile, numbers and «Беру» kept — rather than making a second one for the
same chat, and the payer is told its feed was kept as it was set up
(`texts.group_kept_notice`), not made their first profile, which only a chat
with none gets; in the chat of a group still on Team it binds nothing, the group
is told its feed is connected, and the link's payer — often a member there,
who cannot renew a group that is not theirs — is told in the DM that nothing
changed there, that the link still works in another group (its button is
under the message), until when the term they paid for runs, counted from the
payment, and to write to support with the invoice's number if a second feed
was not what they wanted (`groups._held`, `texts.team_link_held`). The links
need the bot's username, asked of Telegram at startup and, if that fails,
again every 30 s in the background until it answers; a notice drawn
meanwhile — a Team payment settled in the first pass after a restart — has
its «➕ Добавить в группу» all the same, leading to the group's menu, which
draws the link when tapped (`billing.message`).

**What becomes of the bot there** comes as `my_chat_member`: removed or
banned, or restricted with no right to send messages — the group is marked
(`present`, `can_post`), nothing more is sent there, what was queued is
dropped, the owner is told in the DM and it is counted
([stats.md](stats.md)); let back — by any link, or by a right given again —
the same, the other way. Rights given back to the whole group (the group's
own permissions, not the bot's) come with no word from Telegram, so the
owner's notice asks them to write `/settings` there: the bot answering in a
group marked muted is what marks it back. A refusal from Telegram when a card is sent says
the same thing and is taken the same way. **A group made a supergroup** gets
a new chat id: the service message that says so (either side of it), or a
send refused with the new id, moves it everywhere it is kept in one
transaction — the group, its profiles, what is queued for it, what it was
sent, the «Беру» on its cards and its own numbers (`store.group_migrate`).

**Who sets it up.** The group's settings are the same screens as a
person's, in the owner's DM: «👥 Мои группы» in `/settings` (shown to whoever
pays for a group) lists them, and a group opens its own menu — where it
stands, its profiles or the parts of its one, the link to add the bot while
it is not added, «💳 Продлить Team». Its buttons carry the group:
`u:g<group id>[.<profile>]:<verb>:<args>`, under 64 bytes, drawn from the
store at every tap. Its owner may change it, and so may the group's admins,
asked of Telegram (`getChatMember`) at every tap, so an admin who stepped
down no longer can; to anyone else a group's button is answered «Этой группы
у тебя уже нет» with their own menu. When Telegram cannot be asked — the
network, a timeout — the tap is answered that it could not be checked and
changes nothing, rather than refused as not theirs. `/settings` in the group says who sets
it up, with a button that opens its menu in the DM (`/start g<group id>`).

**A group with topics** (a forum) sends its feed to one topic: `/here` sent
there by its owner or an admin (`groups.cmd_here`) keeps it in `groups.thread`
and the topic's name in `thread_name`, as the topic's first message gives it;
`/here` in General sends the feed back there. Whether the chat has topics is
what Telegram last showed (`groups.forum`): with each `/start`, `/settings`,
`/here`, a change of the bot's place there and a topic made. Only then does
the group's menu have «🧵 Ветка: …», a screen that says where the cards go and
how to change it. A topic deleted, or topics turned off, and the next card
goes to General and the topic is forgotten (`telegram._post_to`).

A group has no pause, no `/me` and no «Мои группы» of its own; a group whose
bot is not added yet has its menu and its plan, and nothing to change.

## «Беру»: a group's card taken

A group's card has **🙋 Беру** where a person's has «Отписал» and «Блок»:
the group reads the card together, and the question there is who takes the
order. The first tap takes it — one row per card and group in `takes`,
`INSERT OR IGNORE` in one transaction, so of two taps at once one wins —
and the card, which everyone in the group sees, is redrawn with «✋ Взял:
<имя>» under its tags and on its button. A tap by anyone else is told who has
it, in a window; the one who took it lets it go with the same button, and
the card is free again. What a tap is told says «карточка», never «заказ»: a
group's feed may be vacancies. The button carries what it offers (`take:<id>:1` to
take, `:0` to let go): a tap on a copy drawn before the last change redraws
it. Kept: who, when, which card, which group. Counted `took` in the group's
own numbers on the day it was taken, and taken off again when it is let go
([stats.md](stats.md)). A tap outside a group, on a card that group was not
sent, on a message in the group that is not its card, or on one older than
orders are kept is answered and changes nothing. «Отписал» tapped in a
group (an old copy, a forward) is refused the same way: a mark would turn
the card everyone reads into one person's.
A repost reaches a group as it reaches a person.

## «Отписал»: written to the client

`orders` and `maybe` say where orders were found; they do not say which of them
were worth writing to. Every card carries a **📨 Отписал** button beside
«🔗 Открыть пост» (on an admin's card with «Блок», on a row of its own under
it): whoever wrote to the client presses it.

* The mark is the user's own, and every place that names it says so: the
  answer to the tap («Отмечено: отклик отправлен. Видно только тебе. Нажми ещё
  раз - сниму.»), `/help` (a mark for
  yourself that the reply has gone to the client), the menu's `/me` and the
  `/me` line «📨 «Отписал»: N». Only the card tapped is redrawn, and its button
  turns into **✅ Отписал**; nobody else's card changes, and no card names
  who wrote. The users are not a team any more but strangers who each got the
  card: a client written to by one of them is still open to the rest, and
  a name on somebody else's card is nobody's business.
* `/stats` counts it as `pitched` («отписали») under the feed the order came
  from, on the day the order arrived — the same row as its `orders` or
  `maybe` — **one per mark**: two users who wrote to the same client are two.
  So for any range, per feed, it reads as "this many times users went for
  this range's orders", and a feed full of orders nobody takes stands out from
  one that brings work.
* The user's own numbers (`user_days`, which `/me` reads) count it on the day
  of the tap, as `pitched`, by section and by niche.
* **✅ Отписал** takes the mark back, and both counts with it — a thumb slips.
* The button carries what it offers (`pitch:<id>:1` to mark, `:0` to take
  back), not a toggle: a tap on a copy drawn before the last change — one
  `/last` drew, say — changes nothing and brings that copy up to date.
* A tap is taken only on the order's own card in that chat — the message its
  delivery row names, as with «Беру» — or in an admin's DM, where `/last`
  draws cards no delivery row has. Anything else is answered «Эта кнопка
  больше не работает» and redraws nothing: order ids count up one by one,
  and a client that sends button data of its own on any message of the bot
  would otherwise have it drawn as any order there is, free plan or not.

Marks live in the `marks` table, one row per order and user, written in one
transaction with both counts. A mark keeps where it was counted — the feed,
the order's day, the day of the tap and the kinds of the user's numbers — so
taking it back takes the counts off those same rows, whatever the user's
niches say by then. A card older than the order retention window can no
longer be marked — a tap is answered «Эта карточка старше 7 дней — отметить
её уже нельзя», and «Блок» on it points to `/block` — and its marks are
pruned with it; the counts they added
stay, like every other counter. The `orders.pitched` column, where an older
version kept one shared mark per order, is no longer written; it is still
there, and `scripts/dump_all.py` still reads it.

## «Блок»: authors whose posts are not read

Some of what reaches the feed is bots: the same fake order, posted into every
chat they are in, reworded just enough to get past dedup. Every card whose
order knows its author carries, in an admin's own chat, a **🚫 Блок** button
next to «Отписал».

* Admins only, and only on an admin's card: a block quietly costs every user
  whatever that author posts next, and anybody can `/start` the bot. A user's
  card has no «Блок» and says nothing of blocks; a tap on one an older
  version drew is told it is for admins.
* From then on the author's posts stop at the sink: claimed, so they are not
  offered again, counted as `blocked` under their feed, journalled as
  `blocked`, and never queued — no model is billed for a bot. A post already
  on its way is dropped the same way at each step that costs something: before
  stage 2, once a stage-2 slot is free, and after stage 2 answers — a bot's
  burst of copies, all past stage 1 together, is exactly when a block lands.
* A card of theirs still owed in the outbox goes to nobody: it is skipped
  when its turn comes (`delivery:skipped`), a free user's delayed copy
  included — a scam blocked the moment its card landed reaches no one else.
  The copies already sent stay where they are.
* A blocked author's order is nobody's to fold into: a bot that copied a real
  order got the card first, and the client posting it after gets a card of
  their own rather than a link on the bot's.
* One block covers every feed of the platform: the key is
  `<platform>:<id>` — `telegram:<sender id>`, `reddit:<name>`, `hn:<handle>`,
  `boards:<company>`, `mail:<forum>/<handle>` — so a bot spamming twenty
  chats is one tap, and an agency spamming every job board too. In
  Telegram it is the sender's numeric id, not the name on the card: two people
  can share a display name, and a bot changes its own. A channel's own posts
  and an anonymous admin's have the chat itself as the sender and get no
  button — blocking that is `/remove`. Reddit's `[deleted]` gets none either.
* The card tapped, and every admin's copy of that author's cards still in
  the database, is redrawn with
  `🚫 Автор в блоке: заблокировал(а) <name> · <time>`, and the button turns
  into **🔓 Разблокировать**, which lifts the block — a thumb slips. Users'
  copies are never edited for it. Like
  «Отписал», it carries what it offers (`ban:<id>:1` / `:0`), so a tap on a
  copy drawn before the last change only brings that copy up to date.
* Blocks live in the `blocked` table and are never pruned. `/blocked` lists
  them, `/unblock <key|name>` lifts one once its cards are gone.
* `/block` is the same block for an author with no card to press it on —
  and those cost the most: a chat-activity bot posts thousands of messages a
  week, stage 1 throws every one out, and not one becomes a card. It finds
  the author in the journal, so it blocks only someone who posted in the
  last `JOURNAL_DAYS` — a typo blocks nobody rather than a stranger — and
  says how many posts each one left there, which tells a spam bot from a
  person at a glance. It takes the key, a Telegram id, or a handle, case
  aside: `@name` is a Telegram username and nothing else, `u/name` a Reddit
  account, a bare number a Telegram id, a bare word any of these or an id or
  forum handle elsewhere. Never a display name: those are not unique, and
  plain «Анна» is not the «Анна Смирнова» somebody meant. Entries are parted
  by commas and newlines, and by spaces only between words that each say
  what they are — `@a @b telegram:123` — so bare words side by side stay one
  name: «John Smith» matches nobody, rather than `john` on Hacker News and
  `smith` on Reddit, and `mail:li/acme corp` is the LinkedIn company it
  names. A list is blocked whole or not at all: one entry that names nobody,
  or several authors, is answered with what each entry would block, and
  nobody is. A key typed whole wins over a namesake — Hacker News handles
  keep their case. Any admin's card of theirs still on disk is redrawn as
  the button would, and `/unblock` takes the same id or handle back.
* `/block` looks names up in the journal: with `JOURNAL_DAYS=0` it has
  nothing to look in and says so; the button still works.

The author is whoever wrote the post the order was read from — the pipeline
writes it into the payload as `author: {key, name}`, over anything stage 2's
answer brought under that name — not the `client` stage 2 may have read out of
the text: a bot advertises somebody else's handle as often as its own, and a
post must not get to choose whom an admin's tap blocks. Orders from before this
have no author, and no button.
