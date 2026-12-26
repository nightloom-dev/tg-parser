# The pipeline: the strict gate and dedup

The feed is for freelancers and for people after a staff job in five niches —
development, design, video, 3D graphics and Web3, with the sub-niches of
`core/niches.py` —
and has two sections, orders and vacancies. Copywriting, SMM, targeting, SEO and
marketing are not niches: posts about them are turned away for everyone —
unless they are for a crypto, blockchain or web3 project or company, where
Web3 takes any role. Web3's sub-niches are roles (smart contracts and
blockchain, other engineering, marketing and growth, community and moderation,
BD and sales, research, trading, product, support, legal, finance, HR,
operations and the rest), since its listings
come mostly from the crypto job boards ([boards.md](boards.md)); web3
development is filed under both Development's `web3` and Web3's `contracts`,
and any other engineer at a web3 company under Development's own sub-niche and
Web3's `web3_dev`. The roles that Development or Design could claim too carry
`web3_` in their key, since a bare sub-niche says its niche.
A niche is what is handed over, not the tool it is made with: a model, a
render, a visualization or a game's models made in Blender, 3ds Max or Unity
are 3D (`three_d`), never development, which is building software, in code or
on a builder — a Blender add-on, a game's logic, a three.js viewer, as much as
an n8n workflow or a Tilda site. Stage 2's prompt says so, and stage 1's names
3D as a niche of its own and a render as 3D whatever its tool; before 3D was a
niche, renders reached the developers. Its sub-niches' keys say 3D
(`models3d`, `assets3d`, `viz3d`, `anim3d`, `print3d`…): a bare "print" or "models" a model
writes under Design or Development is no sub-niche of 3D, and does not move
the post there. 3D animation is Video's `animation` as well as 3D's `anim3d`,
and the code files it under both (`niches.ALSO`), so the video readers who
picked animation before keep it; animation alone may be 2D and brings no 3D
with it, but `animation` named under 3D is `anim3d`. Video named with no
sub-niche stays any sub-niche of it.

A sub-niche cut out of an older one (Shopify stores out of `cms`, YouTube out of
`editing`) is in `niches.SPLIT`, and a profile narrowed to the older one was
given the new ones once (`store._split_subs`, marked by `PRAGMA user_version`),
so nobody lost posts to a finer catalog. The next split needs its own step
there. A sub-niche that was nowhere before (`gamedev`, `qa`) is added to
nobody's narrowed profile: its posts named no sub-niche until then, and went to
every reader of the niche.

## The two gates

Stage 1 reads bare messages in batches on the cheap model and is tuned for
recall: yes to anything that might be an order or a vacancy in one of the
five niches, no to self-promotion and CVs, ads, digests, chatter, bait and
every role outside them. Stage 2 sees one message with its context on the
expensive model, so it is where the criteria belong. Besides what the card
shows, it returns:

* `section` — `order`, work with an end: a result to hand over, a stated
  number of pieces ("8 videos a month"), pay by the project or the piece, or a
  contract with a stated term, even paid by the month; or `vacancy`, a person
  wanted for a role: a seat with the employer (full-time, an office, an
  internship, a salary), or a role with neither a result nor a term, paid by
  the month or the hour. The words "freelance", "contract" and "remote" decide
  nothing: vacancies on Reddit use them as often as orders. A short post that
  only says who is needed is an order, and an answer with a section the code
  does not know is read as one —
  after case, spaces, a list and the Russian «вакансия» or «заказ» are read
  as the word they spell, so "Vacancy" is a vacancy.

* `reject` — the first criterion the message fails, or null:

  | Reason | What it catches |
  |---|---|
  | `not_niche` | work in none of the five niches: SMM, ads, copywriting, SEO, marketing, mass-mailing, marketplace managers, support, sales — unless for a crypto, blockchain or web3 project, which is Web3; and building an automation *for* any of those (n8n, Make, Zapier) is development, and making their visuals or editing their videos is design or video |
  | `ad` | course, school or channel promos (a design or video course too), service offers, affiliate posts, and mass recruiting for AI-training, data-annotation or "remote tasks" platforms, whatever role it names. Not a job board's post of one opening — its employer, its role, the pay or a link to apply — however it ends ("Register for free at … for more remote opportunities"): the opening is judged, not the board's line |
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

  A reason is read whatever its spelling: case, spaces, hyphens and
  punctuation, and the first of a list ("Self-Promo", `["self_promo"]` are
  `self_promo`), and a reason with a sentence after it is the reason it
  starts with ("self_promo because the author…" is `self_promo`). A reason
  that is none of these is still a reason, never an order: a model that
  writes "spam", "advertisement", a number, `true` or an object has turned
  the post away, and it is counted as `rej:unknown`. Not under the model's
  own words: a counter per wording would fill `/stats` with sentences, and
  the words are in the journal's `raw`. What a model writes for "nothing" is
  no reason: null, false, 0, an empty string or list, a dash, and the words
  "null", "none", "N/A", "no", «нет», "none of the above" and the like
  (`llm._NOTHING`); read as a reason, they turned clean orders away. An
  unknown reason used to be read as no reason, and a self-promotion that
  quoted its own work went out as a clean order.
  The journal keeps stage 2's answer twice: as read (`answer`) and as the
  model wrote it (`raw`).

* `evidence` — a fragment copied verbatim out of the message that names the
  work to do: the thing to build, design or film, or the technology, tool or
  format to do it with («лендинг на Tilda», «логотип для кофейни»,
  «смонтировать ролики для Reels»).

What the card shows in stage 2's own words — `title`, `description`,
`red_flags` and `budget`, the pay as written (`llm.WRITTEN`) — comes in Russian
whatever the language of the post, and once more in English under the same key
and `_en` (`title_en`, …), in the same answer: the bot's users read it in
Russian or in English ([bot.md](bot.md#languages-russian-and-english)), and one
reading of a post serves both. A reader in English gets an English word
wherever it came, a Russian one where it did not; the pay only beside a Russian
one, which the facts are read from. `llm.parse` keeps an English word only when
it is a text (`red_flags_en` a list of them), so a model that writes an object
there costs the card its English, never the card. The facts are read from the
Russian `budget` alone; `budget_en` is only drawn.

`is_order: false` means nobody is offering work at all, and the post ends
there — unless the same answer names a reason. The prompt keeps `is_order`
true for anything that fails the criteria, so a reason is the model saying it
did see an offer of work, and the reason is what counts: a post answered
`false` and `digest` at once is counted as a digest. A section is no such
word, since every answer carries one — a job seeker's CV is about a job too —
and neither is a verbatim quote: a question names the technology it asks
about too. So the key's own line in the prompt says that a vacancy is an offer
of work as much as an order: written beside `"section": "order" | "vacancy"`,
`is_order` read to nemotron-3.5-super as "an order, not a vacancy", and it
answered `false` for a third of the vacancies in `evals/hard_cases.jsonl`,
which dropped them, though the paragraph after the keys said otherwise.
`is_order` is read as a model writes it: true and false, 1 and 0, and
"true", "yes", «да», "false", "no", «нет» in any case. Anything else is no
verdict, and the next model is asked (see
[llm.md](llm.md#models-and-providers)); a model that wrote 1 for true and
was not read had every post it answered cost a paid call, and was set aside
as down after three.

Chatter, news, a question or a CV is nobody offering work. A business owner
asking whom to hire, or which agency or freelancer to pick, to build or fix
their own site, app or bot, or to make their design or video, is not that
kind of question. Stage 1 says yes to it as a client with a task, and stage 2
sets `is_order` true for it, so it is judged by the reasons like any other
offer of work. Stage 1 also lets through a request that bundles SEO or
marketing with building or rebuilding the site, for the build; stage 2 then
weighs it like any other.

An answer with no title, stack and description — a Hacker News post that
hires for several roles, or a LinkedIn listing that is only a role, a company
and a place, reads that way to some models — is still delivered: the card's
title is the post's first line with a word in it (cut at 100 characters), or
none, and the card is titled by its section in its reader's language, when no
line has a word; its description is the post itself, and both are the post's
own words for a reader in English too, whatever English the model wrote (a LinkedIn listing's card adds the note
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
lands in tier B however confidently it was written. Found means the post's
own words in the post's order — case, spacing, punctuation and markdown
aside, and word endings too: models quote a Russian or Ukrainian phrase in
the nominative («проработка материалов» out of «на проработку материалов»),
which sent five real design and video orders of one week to tier B. So when
the letters differ, the quote's words longer than three letters are held
against the post's by their first five, the stem `dedup.shingles` uses,
still in order.

Tier B, doubtful, is stored and counted (`maybe`) and sent to nobody
(`pipeline.UNSENT_TIERS`): users judge a feed by its worst cards, and nothing
is lost by holding these back. An admin's `/last` draws them, marked
«🤔 Спорное - подписчикам не уходит» with why, and the journal's `card` says
`held: doubtful`, so a card held back on purpose is told from one that failed
to go.

A vacancy with no reason is tier V, quote or not, as it always was: its role
is the work, and a listing that is only a title has nothing else to quote.
Its card is tagged «💼 Вакансия» and goes to the users, like an order (see
[Users](bot.md#users-setup-settings-and-who-gets-cards)). With nobody set up it
is stored and counted and goes nowhere:
`/status` says so, and the admins get a DM about it once a day. Dedup keeps to
one side of that line: a vacancy repeats only a vacancy and an order only an
order (see [Reposts and duplicates](#reposts-and-duplicates)).

A vacancy whose post is only a title, a company and a place (`Post.title_only`:
a LinkedIn alert's listing, see [LinkedIn job alerts](mail.md#linkedin-job-alerts-by-mail))
is a vacancy's card like any other. The letter has no description and
linkedin.com is not read, so the card says who hires, for what role and where,
and that the rest is behind the link — which, for someone looking for a job,
is the point. Until vacancies were a section it was rejected as `title_only`
instead: from 5 to 10 October, LinkedIn's first days, such vacancies were 211
of the 217 cards its alerts made, in a feed that was for orders. Older days'
counters still hold `rej:title_only`, which `/stats` labels as an old reason.
LinkedIn is taken to have no orders at all (`Post.vacancy`): a listing whose
title says contract or freelance is a vacancy too, by stage 2's prompt and,
where a model reads it as an order all the same, by the pipeline. A contract
that is only a title on a job board is an order's card, as it was: tier A with
no quote, since its title holds nothing to quote but the role, which the prompt
rules out as one (`llm.tier`), and tier B would reach nobody.

## What is read out of a post

Every post stage 2 lets through is read once, whoever the users are, into the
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
| `country` | ISO 3166 alpha-2 code or null | where the client or the job is, when the post says so; else the one its signs give away, else the feed's, from `/geo` |
| `bot` | `{"chance": 5–99, "signs": [str, …]}` or absent | how likely the author is a bot, in per cent, and what gave it away ([below](#is-the-author-a-bot)) |
| `country_from` | `"signs"`, `"feed"` or absent | where `country` comes from when the post does not name it: its signs, or its feed |
| `only_from` | `[region, …]` of `facts.REGIONS` | the regions the performer must live in, when the post makes that a condition of taking the work (citizenship alone is none); `[]` when anyone may, or it cannot be told |
| `work_format` | `remote`, `office`, `hybrid` or null | vacancies only |
| `location` | text or null | vacancies only, as written |
| `company` | text or null | vacancies only |

**Niches.** The model is shown the catalog's keys with what falls under each
and answers `{"design": ["brand"]}`; the code keeps only keys the catalog has
(`niches.clean`), so a niche or sub-niche it invents never reaches the stored
order. A sub-niche filed under the wrong niche moves to its own: sub-niche
keys are unique across the catalog for that reason. The niche it was filed
under is kept only when the model named something else under it, a
sub-niche of its own or one the catalog does not know: `{"dev": ["uiux"]}` is
`{"design": ["uiux"]}`, as `["dev/uiux"]` always was. A niche spelled from
its label is read as its key: "3d" is `three_d`, since a key starts with a
letter. Left behind with `[]`
it read as "development, any sub-niche", and a web-design order reached every
developer. A post that spans two
niches — a design and its layout, a video and its motion graphics — carries
both. The niche is required: users are matched on it, so a post let through
without one would reach nobody. An answer that lets a post through and names
no niche the catalog has — the key left out, or only keys it does not have —
is not taken (`llm._verdict`): the next model of the chain is asked, as for an
answer with no JSON (see [llm.md](llm.md)). When every one of the
`LLM_JSON_ATTEMPTS` tries answers that way, that is the chain's verdict: the
post is turned away as `no_niche`, a reason of the code's own that the prompt
never names, counted `rej:no_niche` and journalled with what the model wrote.
It used to be set aside and asked again every six hours for the week the
queue keeps a post — about ninety billed calls, at temperature 0 to the same
answer — and end as nothing. A try that got no answer at all among them (a
refusal, no JSON) is still no verdict, and the post is set aside as before.
Work outside the five niches is turned away as `not_niche`, never let
through with none. The `no_niche` counter (no `rej:` in front) is a guard
that should read zero: an order stored with no niche anyway is logged as an
error and reaches nobody.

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

**Who may take the work** is `only_from`, apart from `country`: a US company
hiring worldwide is a `country` and no `only_from`, "US-based freelancers
only" is both. It is where the performer must live, as the setting it meets
asks «where do you live»: a citizenship alone («только граждане РФ») is no
condition, since a Russian in Belgrade is one all the same and lives in
Europe. Stage 2 writes what the post says — country codes or region words
(EU, CIS, LATAM, APAC, EMEA…), a state or a city as its country's code ("CA or
TX" is the USA, not Canada) — and `facts.regions_of` places each in a region:
the USA and Canada on their own, as they are asked for; Europe with the UK,
Ukraine and Moldova; the CIS (`cis`, «СНГ») as Russia's neighbours with
Georgia; Turkey, Egypt and the Gulf as the Middle East (`mena`); then Asia,
Latin America, Africa, and Australia with Oceania. The region screen says
where the border countries are. Regions rather than countries, because that
is how posts ask and how a user can answer; a region word is read as widely
as it is used, before the region of the same name: "Europe" takes in the CIS
and Turkey, where much of this audience moved, «СНГ» Ukraine and the Baltics,
"Asia" Central Asia, "MENA" and "Africa" the Maghreb and Egypt both, "North
America" Mexico, "America" («Америка») the whole continent, APAC Australia,
EMEA everything from Lisbon to Cape Town; the EU's own words ("EU", "EEA",
«ЕС») are Europe alone. A post that names several places takes every one —
«из Европы или Америки» is both, and a user in either gets the card — and the
prompt asks for each region as the post names it, never narrower, so "Europe"
is not written as the EU. It is `[]` — anyone —
unless the post makes living somewhere a condition: where the client is, a
listing's location line ("United States (Remote)", which is `location`), a
time zone or hours, "preferred", a language, the contract's law or payroll
(ТК РФ, W-2, 1099), self-employment, a bank or a way of payment, a place left
out ("except US persons", «кроме РФ») or moved away from («релокация из РФ»)
are none. And it is `[]` whenever the code cannot read it whole — a place it
does not know in the list, "N/A", "NA" or "no" (Namibia's and Norway's codes
are given up for it), the US time zones ET, PT and MT (Ethiopia's, Portugal's
and Malta's letters), a word that says anywhere — since a condition misread
keeps the card from the people it was for, and an extra card costs less than
a lost order.

**The signs of a country.** Most Telegram orders name no country, and a filter
can only leave out one it knows. `facts.country_by_signs` reads it off what a
Cyrillic post mentions anyway: services only one country works with (Яндекс,
VK, Avito, Bitrix, GetCourse; Новая почта, monobank, ФОП; ЕРИП, Kufar), phone
codes, sites in `.ru`, `.ua` and `.by`, hryvnias, Ukrainian and Belarusian
letters. Russian alone says nothing, since half of Ukraine's clients write in
it, and neither do flags or «РФ», which ads list and posts leave out («кроме
РФ»). `country_from` is then `"signs"`.

**A feed's country** fills the gap that is left: a post that neither names a
country nor gives one away is taken to be from its feed's
(`store.feed_countries`) — `country` is set and `country_from` is `"feed"`.
A feed gets one in two ways:

- **From its own posts** (`pipeline.learn_country`, `facts.country_of_feed`):
  the people whose Cyrillic posts name a country or give one away are counted,
  each once, and when there are at least `FEED_VOICES` and `FEED_SHARE` of
  them are from the same country, that is the feed's. Only for its Cyrillic
  posts. Looked at once a day, out of the newest 3,000 posts in the journal,
  by the first post that needs it; a chat just added is judged by its last
  1,000 messages, before its first order. Two weeks of 26 chats: 11 got a
  country, none of them a wrong one, most within a day; the rest have too few
  posts that say.
- **From an admin**, with `/geo`: for all of the feed's posts, and above what
  they give away. `/geo <feed> -` is no country at all, `auto` leaves it to
  the posts again.

It is for a feed whose posts are from one country and seldom say so: "Hiring a Python dev, DM me" from r/daily_techjobs_india
is India's, and reaches nobody who left India out. The post's own country
always wins, and `country_from` is the pipeline's to write, never the
answer's. Posts already stored keep what they had; `/list` shows each
feed's country under its platform.

**The card** is drawn in one place, `telegram.render`, in its reader's
language (the examples below are the Russian), and read on a phone in two
seconds: what, how much, which niche, where. In blocks, a blank line
between them:

1. the title in bold, cut at a word with «…» past 70 characters
   (`TITLE_CHARS`); under it the line a reader decides on, the section and
   the pay («📝 Заказ · 💰 $500», «💼 Вакансия · 💵 5000 € (≈ $5 400/мес)»). The
   pay is as written, under the icon of the filter that reads it — 💰 a
   budget, 💵 a salary — with what the filters compared when that is not
   what is written: the dollars of another currency («💰 50 000 ₽ (≈ $550)»)
   and the month of a rate («💰 $20/час (≈ $3 200/мес)»), so a $20 order
   that passed a $1 000 threshold explains itself. A vacancy's dollars are
   always a month of it and say so, whatever the unit written. An order
   with no budget
   says «💰 Бюджет не указан»; a vacancy that names no salary says nothing
   of it. Then, for a vacancy, its company, format and place («🏛 Northwind
   Labs · 🔀 гибрид · 📍 Алматы» — 🏠 remote, 🏢 office, 🔀 hybrid); then the
   niches («🎨 Дизайн: Логотипы и фирменный стиль»);
2. the gist — the first two or three sentences of stage 2's retelling, about
   400 characters — then the stack and the red flags. A post that is only a
   title says so instead («📭 Это только заголовок — описание по кнопке
   ниже»);
3. the client — left out when it is the company the card already names —
   then how likely its author is a bot and why, where the platform lets us
   tell («🤖 Вероятность, что автор - бот: 90% · нет @имени, новый аккаунт»),
   then the platform, the feed and the time posted with its zone («👽 Reddit
   · r/forhire · 🕐 29.09 20:28 МСК»; any other `RECAP_TZ` is written as an
   offset, «UTC+5»). A card whose button leads into a chat with no public
   name says so under that line («🔒 Чат закрытый: пост откроется, только
   если ты в нём состоишь»). Then the post's other copies, each a link named
   by where it leads — «@chat», «r/forhire», «HN», and a chat with no public
   name by its title when it is one the bot reads (cut at `LINK_CHARS`, 24),
   so a member knows it for theirs, or «закрытый чат» — three at
   most (`texts.REPOSTS_SHOWN`) and a count of the rest («🔁 Ещё в 5 местах:
   @chat · r/forhire · HN +2»). A LinkedIn alert's card says «🟦 LinkedIn»
   and no feed: the feed is the owner's saved search, whose place can
   contradict the card's;
4. the post's own words (`orders.text`) folded in a `<blockquote expandable>`,
   cut with «…» to whatever room the card has left under Telegram's 4096
   characters. A card from before the text was kept folds the retelling
   instead, where the gist cut it short. A title-only post folds nothing: its
   words are the title, the company and the place the card already shows.

The post itself is the first button, «🔗 Открыть пост»: of a post's copies
it opens the first one anybody can open, and one in a closed chat only when
every copy is in one (`telegram._open_link`). «📨 Отписал» is
beside it; on an admin's card with «🚫 Блок» the two marks get a row of their
own under it, since three to a row would cut the labels short. A card with no
title is titled «Заказ» or «Вакансия», and its second line does not repeat
the word. A feed's title that names its platform
(«HN · Who is hiring?») loses that name after the platform's own.
Everything a post or a model wrote is escaped. What only an admin's card
says — why a doubtful card or one with no niche went to nobody, who blocked
its author — is never on a user's.

## Is the author a bot

Chats are full of accounts that post orders nobody will pay for. The card
says how likely its author is one, in per cent, with what gave it away, and
that is all it does: no card is held back for it, and no user can filter on
it.

`bots.judge` sums what each sign is worth, and a chance is what the sum
comes to. No model is asked. What it goes by:

| Sign | On the card | Where from |
|---|---|---|
| `program` | это аккаунт бота в Telegram | the platform calls the account a bot: 99%, nothing else is looked at |
| `nameless` | нет @имени | `Post.account`: no public name to write to |
| `hidden` | невидимые символы в тексте | the post opens with zero-width characters, which is how a filter by words is dodged |
| `copies` | тот же текст у других аккаунтов | another account posted half of the same words or more; two such accounts count twice |
| `busy` | пишет слишком часто | `BUSY` posts or more in the journal, which keeps `JOURNAL_DAYS` days |
| `new` | новый аккаунт | `Post.account`: on Telegram, a number past `NEW_ACCOUNT` |
| `repeats` | повторяет один текст | one text `REPEATS` times or more |

The author's own posts are all of theirs in the journal, orders or not; the
others' are the ones stage 2 read (`store.posts_near`). A platform that says
nothing of its accounts (`Post.account` is `None`) gets no estimate: today
only Telegram does, and there a channel that posts as itself has none either.

The weights are a fit over 155 authors of two weeks' orders in December 2026,
told apart by hand: judged by weights fitted without them, 28 of 34 bots came
out at 50% or more, and so did 2 of 120 people. Those labels are one reader's
opinion. The bots it misses have one or two posts and an old account; the
people it takes for bots repost one ad on a timer.

## Who gets a post

Every post is held against every user's settings once its card is stored, by
plain filtering on what was read out of it — no model is asked, so a post
costs the same whether ten users get it or a thousand. `core/match.py` is the
whole of it, and `telegram._readers` the one place that calls it. The readers
are read afresh for every post (`store.active_users`), but a profile whose
settings are as they were is not parsed again (`store._parsed`): that was two
thirds of a post's fan-out, a third of a second at 10k users on the loop
that sends the cards; what it returns is therefore read and never changed in
place. A user
gets the card when they get cards at all — set up, and not paused, stopped,
banned or unreachable — and all of these hold for one of the profiles their
plan matches them on (the oldest first, as many as it allows;
[billing.md](billing.md#profiles)):

| Filter | Passes when |
|---|---|
| section | the post's `section` is one of the user's sections |
| niche | some niche of the post is one of the user's, and for it the user takes the whole niche, or the post names no sub-niche of it (`[]`: it could not be told), or they share a sub-niche |
| place | some place the post came from — its own, or a repost's folded into it — is not one the user left out: a platform (Telegram, Reddit, Hacker News, the job boards), LinkedIn, or the forums by mail. The bot names them (`telegram._places_of`) and hands them to the matching, which names no platform; given none — to a user who keeps none of the places this host reads — no post is left out by it |
| budget, orders only | `budget_usd` is at least the user's minimum — a rate is already a month of it — or, with no dollar figure, the user shows orders without a budget. A vacancy's salary is not held to it |
| salary, vacancies only | the same way against the user's lowest salary: `budget_usd` — a month of the salary, whatever it was written per — is at least it, or, with no dollar figure, the user shows vacancies without a salary. An order's budget is not held to it |
| work format, vacancies only | the post's `work_format` is not one the user left out; a vacancy that names none passes |
| country | the post's `country` is not one the user left out; a post that names none passes |
| currency | the post's `currency` is not one the user left out; a post that names none passes |
| region | the post's `only_from` is `[]`, or names the user's `home_region`. A user who said nothing (`null`) is kept from a post only when it takes nobody but a one-country region's — "US only", "Canada only" — whose country they left out |
| plan | some place the post came from, and not one the user left out, is one their plan gets (`Allows.closed`: Reddit is on Pro and Team, [billing.md](billing.md#the-plans)). Not a filter of theirs, and so named last: a post is held back by the plan only when it fitted everything they chose |

The place, the budget, the salary, the format, the country and the region
filters apply only when the user's plan has them (`users.allows`). `match.why_not` names the first
filter a post fails for one profile, in the table's order, and `match.fits` is
that there is none; `match.why_not_user` is the same over every profile
matched, the reason of the one that came closest when none fits. Some posts reach nobody whatever the settings
(`match.deliverable`): a doubtful one (tier B), one an older version kept from
every chat, and one with no niche of the catalog (`niches: {}`, which stage 2
no longer lets through; orders from before the niches have it) — stored,
counted (`maybe`, `no_niche`) and shown to the admins by `/last`. A post that
matches nobody's settings is logged as such; with no user getting cards at
all, the admins are told once a day.

## Reposts and duplicates

The same order shows up more than once: copied between chats, bumped the next
morning, or — the case that used to slip through — deleted and posted again a
few hours later. A reposted message carries a new id and a new link, so nothing
upstream recognises it, and `DEDUP_WINDOW` used to forget it after 30 minutes.
It is a day now, and a week (`DEDUP_HASH_WINDOW`) for the same words posted
again: freelance chats are bumped every morning, and a day to the minute let
a bump a few minutes later than the day before through as a new order, the
same card to every user each day. The hash is one indexed lookup however far
back it looks, where the fuzzy passes scan; a standing offer reposted monthly
is still read anew. The price: a user who set up after the first card is not
sent it on a bump either, since a fold reaches only who the repost rule below
adds. The matching runs in four passes, cheapest first:

| Pass | Catches | Cost |
|---|---|---|
| `text_hash` of the message | a verbatim repost, incl. deleted-and-resent, unless two people of one platform posted it | one indexed lookup, **before** stage 2 |
| stemmed word overlap | throws out everything unrelated | a set intersection per candidate |
| client, pay, company | keeps apart two orders the retelling cannot tell apart | three comparisons per candidate |
| `SequenceMatcher` on the parsed fields | a repost that was reworded | full ratio, only on what survived |

Which orders a new one may be folded into goes by tier
(`pipeline.FOLDS_INTO`): a clean order only into a clean order, a doubtful one
into a clean or a doubtful one, a vacancy only into a vacancy. A repost folded
into a card that reached fewer people reaches fewer people itself — a clean
order folded into a doubtful card, which went to nobody, would be lost — and
an employer hiring staff is not the same lead as a client with a task. The
hash pass, before stage 2 knows the tier, folds into clean orders only; a
repost of a vacancy or of a doubtful card costs one stage-2 read and is folded
by the passes after it. Nor is an order whose card reaches nobody whatever
the settings a fold target, in either pass (`store._FOLDABLE`): one an older
version hid, and one with no niche — stage 2 named none (`{}`), or it was
stored before niches were, which is every order of the team's feed for the
day after the deploy. Folded into one, the repost would reach nobody too and
count only as a dupe; read on its own, it gets a card.

The first pass is the one that pays for itself: an exact repost is folded into
its original without the expensive model ever seeing it again. It hashes word
characters only, so an added emoji, a swapped dash or re-flowed whitespace is
still the same message; an appended "UP, ещё актуально" is not, and falls
through to the fuzzy passes. The same post put up in several subreddits
arrives as the same title and selftext from each, so the copies hash as one
and are folded before stage 2. A crosspost made with Reddit's own button
arrives with no body, only its title, and the hash does not match that to the
original.

The middle pass exists because `SequenceMatcher`'s own cheap bound is useless
here — it compares character counts, and two unrelated Russian orders of similar
length score about 0.7 on that, right at the threshold. Comparing the first five
characters of each word (enough to survive Russian case endings) puts unrelated
orders under 0.3 and real reposts over 0.5, which is what makes scanning a day
of orders cost ~2 ms instead of ~150 ms.

The last pass takes `DEDUP_RATIO_CLIENT` (0.6) instead of `DEDUP_RATIO` (0.72)
when both orders name the same client: one person reposting their own task
rewrites more of it than a copy-paste between two chats does. `DEDUP_RATIO`
is for the rest: one of the two names no client, or the names may be one
written two ways.

Two orders that read alike are still two when what the retelling leaves out
tells them apart (`dedup.apart`). Stage 2 retells every order in one shape,
what to do and what to hand over, and the client, the pay and a vacancy's
company are not in it: two clients asking for a logo on the same day, one for
a coffee shop and one for a bakery, read as one repost, 0.8 to 0.9 alike, and
the second order used to be folded into the first and reach nobody. So the
fuzzy pass folds neither two clients whose names cannot be one (`@kate` and
`@ivan`, where `@kate` and `t.me/kate`, `Acme` and `Acme Inc.` may be one), nor
two sums (`budget_usd`), nor two employers. Each counts only when both orders
name it: a repost that leaves out the budget is still the repost. A miss goes
the safe way, a repost that names its client another way is a second card,
never an order lost. The hash pass, before stage 2 has read any of this, keeps
apart the same words from two authors of one platform (`Post.author_key`):
«пишите в лс» is a different person each time. A channel's own post names no
author, and two platforms' ids cannot be compared, so a channel's copy and the
same post on Reddit and on a forum are still folded by the hash.
`tests/test_dedup.py` holds both sides: the review's pairs of two clients'
orders that were folded, and the reposts that must stay one card.

A repost never re-sends a card, and reaches nobody a second time. It is
appended to the original's link list and counted (`dupes`), where it came
from goes into the payload's `also_from`, and the cards already sent are not
edited for it. The bot is told of it (`notify.reposted`): a repost from a
place none of the order's copies came from reaches the users who left those
out and keep this one, queued like any card. With every user's card a copy of its own, one
repost was an edit per user, and Telegram's limits went on edits that told
nobody anything new. The links show on every card that goes out after the
fold and on `/last`, where an admin finds the live link when the first
message was deleted.
