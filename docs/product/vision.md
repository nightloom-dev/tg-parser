# Product vision: an order and job feed for freelancers

This is what tg-parser becomes: a Telegram bot that any freelancer can start,
pick their niches in, and from then on get every fresh order and vacancy that
fits them, a minute after it is posted somewhere. It replaces the internal
feed the nightloom team ran for itself. The reading side — the platforms, the
two gates, dedup, the claim ledger — stays; what changes is who the feed is
for and how a post finds its readers.

Decided with the owner on 2026-11-16. The decisions taken later without the
owner are in [decisions.md](decisions.md); the work is cut into
[milestones.md](milestones.md).

## Who it is for

* **Solo freelancers**, Russian-speaking, from the CIS, who take clients both
  in the CIS and abroad. One person, one or two niches, answering clients
  themselves. Studios and teams are not the first target; a small team that
  shares one feed buys Team, a feed into its Telegram group (below).
* **People looking for a staff job** in the same niches. Vacancies come up one
  and a half to two times as often as orders, and many users want them, so
  they are a section of their own, not a by-product.

## Niches

Three niches at launch, Web3 and 3D graphics added since, each with
sub-niches the user picks from:

| Niche | Sub-niches |
|---|---|
| Development | frontend; backend; fullstack; mobile apps; desktop programs and browser extensions; games; bots; automation and integrations (n8n, Make, Zapier, APIs); sites on CMS and no-code (WordPress, Tilda, Webflow); online stores (Shopify, WooCommerce); 1C, CRM and ERP; Web3; DevOps and servers; security; QA and testing; embedded and electronics; AI and LLM; machine learning; parsing; data engineering and analytics; architecture and team lead |
| Design | UI/UX and apps; web design; logo and brand identity; graphics and social media visuals; ad creatives; covers and thumbnails; print and packaging; presentations; marketplace cards and infographics; illustration; 2D game art |
| Video | editing; short vertical video (Reels, Shorts, TikTok); YouTube; podcasts and interviews; ads and UGC; AI-generated video; motion design; animation, 2D and 3D; VFX and colour; filming |
| Web3 | any role at a crypto project: smart contracts and blockchain; the project's other engineering; marketing and growth; community and moderation; BD and sales; research and analytics; trading and market making; product and projects; support; legal and compliance; finance; HR; operations and the rest |
| 3D graphics | modelling; game assets and environments; characters; renders and product visualization; interiors and architecture; 3D animation, which is Video's animation too; 3D printing; CAD and engineering |

The catalog lives in the code and changes by commit. More niches come later,
together with the chats that carry them, which the owner adds with `/add`.
Copywriting, SMM, targeting, SEO and marketing are not niches: posts about
them are filtered out for everyone, as they are today.

## Where the posts come from

The same places as today: Telegram chats and channels, subreddits, the Hacker
News hiring threads, the job boards that publish a feed or an API their terms
let a script read (Remote OK, Hashtag Web3, web3.career, CryptoJobsList,
Remotive — added on the owner's request on 2026-11-18, see
[boards.md](../boards.md)) and the mailbox (the n8n and Make job boards,
LinkedIn job alerts). Only the owner adds and removes them. Users do not suggest sources.
The rule that no site whose terms forbid scripts is read stays.

## What a user gets

* **Two sections, «Заказы» and «Вакансии».** Each profile is one of them,
  with one niche; a Pro user keeps up to five profiles. An order is work with an end: a result to hand over, a number of
  pieces, or a contract with a stated term. A vacancy is a person wanted for
  a role, one called freelance or contract too when it names neither.
* **Niches and sub-niches**, chosen with buttons from the catalog. Nothing is
  typed: there is no free-text profile.
* **Filters**, also buttons:
  * the lowest budget an order must have, and whether orders that name no
    budget are shown at all;
  * the same for a vacancy — the lowest salary a month, and whether vacancies
    that name none are shown — and which of remote, office and hybrid are
    wanted;
  * the client's country and currency to leave out — "no clients from Russia,
    no pay in rubles", for example. Every user decides this for themselves;
    nothing is excluded by default.
* **A card in the DM for every match, as soon as the post is read.** The card
  says which section and niche it is, what the work is, the budget (or that
  none is named), who the client is, where and when it was posted, a link to
  the post, and the original text folded underneath. A vacancy card says the
  role, the company, remote, office or hybrid, the location and the salary
  when known.
* **«Отписал»**, the one button on a card: a personal mark that "I wrote to
  this client". Only the user sees it; pressing it again takes it back.
* **Personal statistics**: how many orders and vacancies came over the last
  week and month, by niche, and how many the user marked «Отписал».
* **Control**: change any setting at any time, pause the feed and resume it,
  stop the bot altogether.

What a user does **not** get, on purpose:

* no score of how well an order fits them — judging every order for every
  user costs more than the product can carry;
* no drafted reply to the client;
* no language filter: orders in any language arrive;
* no web cabinet or Mini App: everything happens in the chat with the bot.

## The user's path

1. **/start.** A short greeting: what the bot does, that the first five days
   of Plus are free, and that setting it up takes a minute.
2. **Setup**, three questions, one per screen, each answered with buttons
   and with a way back: the section → the niche → its sub-niches → a
   summary to confirm. The filters — budget, salary and work format, countries and
   currencies to leave out — are answered by their defaults and changed from
   the summary or later, so the first cards are seven taps from /start.
3. **Right after setup** the user sees what the bot would have sent them over
   the last day, so the value is visible at once instead of after the first
   quiet hour.
4. **Every day after**, cards arrive as orders appear. Settings, pause,
   statistics and help are a command away.

Everything the bot says is in Russian or in English, whichever the user
reads, the card's own words included; the admins read Russian.

## The quality bar, the same for everyone

A card reaches users only if it is a real offer of paid work, or a real
vacancy, in one of the niches. As today, the gates throw out ads, courses,
freelancers advertising themselves and CVs, digests of many openings, bait
with money and no task, posts that are already closed, and work that pays
nothing (free tests, "for a review", equity or a revenue share alone). A
repost of an order already sent is folded into it: nobody gets the same order
twice. An author the owner blocked as a bot is not read again.

Posts are read and judged once, whoever is subscribed. Matching a post to its
readers is plain filtering on what was read out of it, and costs no model
calls, so the cost of the product grows with the number of posts, not of
users.

## For the owner

Everything the owner uses to run the bot today stays: whether sources and
models are alive, the logs, the mailbox journal, the list of chats and
subreddits and adding or removing them, blocking bot authors, the per-platform
statistics, the alerts. On top of that:

* **Users**: how many, how many joined today and this week, how many are
  active, paused or gone (stopped the bot or blocked it), how they spread over
  sections and niches; one user's details; banning and unbanning.
* **A broadcast** to every user, with a preview and a confirmation before it
  goes.
* **Product numbers** in the statistics and the daily recap: users, cards
  delivered per niche, the share marked «Отписал». The daily recap goes to the
  owner and admins only, never to users.

## The subscription

Three plans: Free (one profile, three cards a day, two hours late), Plus (up to
two profiles, everything at once, $10 a month) and Pro (up to five profiles, $20),
cheaper for three and twelve months; a new user gets Plus for five days.
Reddit's posts come with Pro and Team only (2026-12-24). A
profile is a section, a niche and the filters. Paid in Telegram Stars, or in
crypto through Heleket.
One place in the product decides what a plan allows. How it works is in
[billing.md](../billing.md); AI features come later.

**Team** (decided with the owner on 2026-11-20) is Pro for a Telegram group:
up to five profiles (seven since 2026-11-25), every card at once and with no limit, sent into the
group, at $49 a month per group, paid by the group's owner. A group's card
has «Беру»: the first to tap it takes the order, everyone in the group sees
who, and only they can let it go. Bought in `/tariff`, bound to the group by
a one-time link, set up from the owner's DM by the owner and the group's
admins.

## Scale and reliability

The product has to hold hundreds to a few thousand users, with one order going
to hundreds of them at once, without losing or delaying cards and without
hitting Telegram's limits. A user who blocked the bot stops being sent
anything. The rule that no post is lost silently extends to delivery: a card
that could not reach a user is counted and visible to the owner.

## How we know it works

* users who finish the setup, out of those who press /start;
* users who get at least one card a day;
* the share of cards marked «Отписал»;
* users who pause, stop or block the bot.
