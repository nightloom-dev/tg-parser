# Milestones: from the team's feed to the product

The [vision](vision.md) cut into five milestones, done one after another on
the branch, each leaving the self-check green. Each has a goal, what changes
for people, and acceptance criteria a reviewer can tick off. The criteria are
about behaviour; how to build it is the implementer's call within the repo's
rules in `CLAUDE.md`.

## Rules for every milestone

- Read `CLAUDE.md`, then only the docs and tests for the area you touch.
- Work on the branch you are given. Never push to `main`: a push there is a
  deploy. Never point anything at the production database; `DRY_RUN` stays on
  for anything you run against real data.
- The self-check (`uv run python test_pipeline.py`) passes at the end, and new
  behaviour has checks in the `tests/` module for its area. Removed behaviour
  has its checks removed, not skipped.
- A change in behaviour updates the doc for its area under `docs/` in the same
  commit; a new setting goes into `.env.example` with a comment; a removed
  setting leaves `.env.example` and the docs.
- "No post is lost silently" holds throughout, and from milestone 4 on it
  extends to delivery: a card that could not reach a user is counted.
- Everything the bot says is in Russian; code, comments and docs in English.
- A product question the vision does not answer: take the simplest choice in
  its spirit and add a line to [decisions.md](decisions.md).
- Commit messages follow `feat(scope): …` / `fix(scope): …` /
  `refactor(scope): …`, several commits per milestone where it helps review.

---

## M1 — Take out what was the team's

**Goal.** Remove everything that only made sense for one team reading one
feed, so the next milestones build on less.

**What goes**

- The 1–5 score of orders and the vacancy check against the team's profile,
  with their settings, their stats counters going forward, their journal
  outcomes and their card lines.
- Drafted replies to the client, the «✍️ Черновик ответа» button and its
  settings.
- The team profile: `profile/team.md`, `profile/portfolio.md` and the code that
  reads them; the start no longer needs them.
- Group and topic feeds: `/bind`, `/unbind`, and posting cards into groups.
  The bot now delivers to private chats only.
- The «📄 исходный текст» link and its signed deep link (the text moves into
  the card in M4).
- Tier B, "doubtful", as something delivered: such posts are stored, counted
  and shown to admins by `/last`, never sent (see decisions.md).

**What stays**: the reading, both gates, dedup, the claim ledger, «Отписал»
(it becomes personal in M4), «Блок» and `/block` for admins, every admin
command that is not about the removed features, the alerts, the journal,
`DRY_RUN`.

**Acceptance**

- [ ] No setting, doc line, `/status` line, `/help` line or test refers to
      the score, the vacancy check, drafts, the team profile or bound topics.
- [ ] The service starts with no `profile/` directory and no `SCORE_*`,
      `REPLY_*`, `VACANCY_CHECK` in the environment; an `.env` that still sets
      them starts with a warning, not a crash.
- [ ] An existing database from production (tables `targets`, scored orders,
      `orders.pitched` as it is today) opens and migrates without losing
      orders, counters or blocks.
- [ ] No model call is made per order after stage 2.
- [ ] Until M4 replaces it, every order and vacancy that passes the gates goes
      to the DM subscribers as today, so the branch is never a bot that
      silently sends nothing.

---

## M2 — The gates read three niches, orders and vacancies

**Goal.** The two gates stop being "IT orders only" and accept orders and
vacancies in development, design and video. Every post that gets through is
read once into the facts users will be matched on.

**What changes**

- One catalog of niches and sub-niches (the table in the vision), with the
  Russian labels the bot will show, in one place in the code. The prompts,
  the matching and the bot all read it from there.
- Stage 1 lets through orders and vacancies in all three niches, still tuned
  for recall. Stage 2 judges them with the same strictness as today:
  ads, self-promotion and CVs, digests, bait without a task, closed posts and
  unpaid work are rejected for everyone; so is anything outside the three
  niches (copywriting, SMM, targeting, SEO, marketing, support, …).
- The proof that a post is real work is no longer "names the thing to build or
  its stack" but "names the work to do" — a design to make, a video to edit,
  a product to build — copied verbatim from the post, as today.
- What is read out of every post that gets through:
  - section: order or vacancy;
  - niche and sub-niches, from the catalog only — anything else is dropped by
    the code; a post with a niche but no sub-niche is valid;
  - the budget as written, plus an amount in US dollars to filter on, or
    "none named";
  - the client's country when the post says it, and the currency of the pay;
  - for a vacancy: remote, office or hybrid; the location; the salary when
    named; the company.
- LinkedIn vacancies that are only a title, a company and a place are kept as
  vacancies (see decisions.md) instead of being dropped as `title_only`.
- The special routing of Russian and Belarusian vacancies to DMs goes away:
  their country and currency are just facts now.
- `evals/hard_cases.jsonl` gains labelled design and video cases, orders and
  vacancies, and posts that must still be rejected (SMM, a designer's
  portfolio post, a video course ad).

**Acceptance**

- [ ] A design order, a video-editing order, a frontend order, a design
      vacancy and a video vacancy, run through the pipeline with the fake
      provider, each come out with the right section, niche, sub-niche,
      budget, currency and country fields.
- [ ] An SMM order, a copywriting order, a designer advertising themselves, a
      course ad and an unpaid test task are rejected, each with its reason
      counted in `/stats`.
- [ ] A niche or sub-niche the model invents outside the catalog never
      reaches the stored order.
- [ ] A budget "$500", "50 000 ₽", "€1.500", "300$/month" and "no budget"
      give a dollar amount (or none) a filter can compare.
- [ ] A title-only LinkedIn vacancy is stored as a vacancy, not rejected.
- [ ] `/stats` reject buckets and their Russian labels make sense for the new
      reasons; old counters on disk still render.
- [ ] Docs for the pipeline and the gates describe the three niches.

---

## M3 — Users and their settings

**Goal.** Anyone can start the bot, set it up with buttons in about a minute,
and change their settings at any time.

**What changes**

- A user is someone who pressed /start. The bot keeps for each: their
  Telegram id, name and username, when they joined and were last active,
  sections, niches and sub-niches, the minimum budget and whether orders with
  no budget are shown, countries and currencies left out, paused or not,
  stopped or not, banned or not, the plan (`free` for everyone now), and
  whether the bot can still reach them.
- Setup on /start, one screen per question, buttons only, edited in place,
  each screen with «Назад»: sections → niches → sub-niches of each chosen
  niche («все» as a shortcut) → minimum budget (none, $50, $100, $300, $1000,
  and whether no-budget orders are shown) → countries and currencies to leave
  out (Russia and rubles, Belarus, Ukraine and hryvnias, Kazakhstan…, or none)
  → a summary with «Готово» and «Изменить».
- `/settings` opens the same screens from a menu, each part changeable alone.
  `/pause` and `/resume`; `/stop` stops delivery and keeps the settings;
  `/start` for someone already set up shows their summary and the menu.
- `/help` explains, in Russian, what the bot does, the sections, the commands
  and that it is free.
- The command menu: users see their commands; admins see theirs too, as today.
- One place decides what a plan allows. With one plan, `free`, that is
  everything.
- Existing subscribers of the old feed get one message inviting them to set up.

**Acceptance**

- [ ] With the fake bot, a new user goes from /start through every setup
      screen to «Готово», including going back a step and choosing «все»; the
      stored settings match what was tapped.
- [ ] Every part of `/settings` changes only that part.
- [ ] `/pause`, `/resume`, `/stop` and `/start` again behave as described,
      and survive a restart.
- [ ] A banned user gets a short refusal to every command, and nothing else.
- [ ] Every screen reads well on a phone: short lines, a clear question, the
      current choice marked, no dead-end screen.
- [ ] The old subscribers' invitation is sent once, not on every restart.

---

## M4 — Every post to the users it fits

**Goal.** Each new order or vacancy goes to every user whose settings it
matches, as a clear card, fast, and without losing or repeating any.

**What changes**

- Matching, without any model call: the section is on for the user; the niche
  is one of theirs and the sub-niche one of theirs (or the post has none);
  for orders, the dollar budget is at least their minimum, or none is named
  and they show such orders; the client's country and the currency are not
  among those they left out. Paused, stopped, banned and unreachable users get
  nothing.
- Delivery to private chats through one queue that respects Telegram's limits
  (about 30 messages a second overall and one a second per chat), so one
  order for 500 users neither trips the limits nor holds up the next order.
  A user who blocked the bot is marked unreachable and skipped from then on.
  A card that could not be delivered for another reason is retried, and if it
  still fails, counted.
- The card, in Russian, for an order: section and niche tags, the title, the
  budget or «бюджет не указан», two or three sentences of what is needed, the
  client, the platform, chat and time it was posted, the link, and the
  original text folded under an expandable quote. For a vacancy: the role, the
  company, remote/office/hybrid, the location, the salary when named, the
  link, and the text folded.
- «Отписал» is personal: it marks the card for that user only, the button
  turns to «✅ Отписал», a second tap takes it back. Other users' cards are
  untouched.
- Admins also see «🚫 Блок» on their cards, which blocks the author for
  everyone, as today.
- A repost folded into an order already sent reaches nobody again.
- Right after setup, up to five matching posts from the last day, oldest
  first, under a line that says what they are.
- `/me`: the last 7 and 30 days — cards received by section and niche, and
  how many were marked «Отписал».
- `/last` keeps working for admins, with doubtful and undelivered orders
  marked as they are.

**Acceptance**

- [ ] With several fake users of different settings, each new order reaches
      exactly the users it matches; a table of cases covers every filter,
      including "no sub-niche", "no budget" and a left-out currency.
- [ ] 500 matching users for one order: every one gets the card, the send rate
      never exceeds the limits, and an order arriving meanwhile is not held
      back until the 500 are done.
- [ ] A user who blocked the bot is marked unreachable after the first
      failure; a temporary failure is retried; a lost card is counted.
- [ ] «Отписал» on one user's card changes neither another user's card nor
      their statistics.
- [ ] A repost reaches nobody twice; a restart in the middle of a send neither
      loses nor duplicates cards.
- [ ] A card with a very long original text still sends.
- [ ] The cards read well on a phone, for an order, a vacancy, a title-only
      vacancy and an order with no budget.

---

## M5 — The owner's view and the subscription groundwork

**Goal.** The owner sees how the product is used and can run it, as they run
the reading side today.

**What changes**

- `/users`: totals — all, new today and this week, active this week, paused,
  stopped, unreachable, banned — and how they spread over sections and
  niches; the latest sign-ups.
- `/user <id|@username>`: one user's settings, plan, when they joined and were
  last active, cards received and marked.
- `/ban` and `/unban` a user.
- `/broadcast`: the admin writes the message, gets a preview with «Отправить» /
  «Отмена», and a report afterwards of how many it reached; it goes through
  the same delivery queue and never blocks order cards for long.
- `/stats` gains a product block — users, cards delivered per section and
  niche, the share marked «Отписал», cards lost; the per-platform reports stay
  as they are.
- The daily recap goes to admins only, with the product block in it.
- `/status` shows the number of users and the delivery queue.
- `/plan <user> <plan>` sets a plan, as groundwork; `free` is the only plan
  that exists.

**Acceptance**

- [ ] Every number in `/users` and the product block of `/stats` matches a
      fixture of fake users and deliveries.
- [ ] A broadcast to 1 000 fake users respects the limits, reports the right
      counts, and order cards still go out during it.
- [ ] A non-admin gets "только для админов" for every one of these commands.
- [ ] The recap reaches admins and no user.

---

## After M5: the review

One review of the whole branch, against this file:

1. **Requirements**: every acceptance box above — done, partly, or not — with
   where in the code or tests it is shown.
2. **Code**: correctness, and the repo's rules — nothing lost silently,
   dependencies point inwards, nothing secret logged, migrations safe on the
   production database as it is today.
3. **UX**: every screen and card the bot can show, read as a user on a phone,
   in Russian: wording, length, buttons, empty states, errors, what happens
   after each tap.

Then the fixes, the full self-check, a `DRY_RUN` replay of the captured posts,
and a draft pull request with a report for the owner.

---

## M6 — Plans and paying for them

The owner set them on 2026-11-20; how it works is in
[billing.md](../billing.md), and what was decided along the way in
[decisions.md](decisions.md#plans-and-paying-for-them).

- Free (one profile, three cards a day, two hours late), Plus (one profile, three since 2026-11-25,
  everything at once, $10 / $25 / $100 for 1 / 3 / 12 months) and Pro (up to
  five profiles, $20 / $50 / $200). A new user gets Plus for five days from
  the first «Готово».
- A profile is a section, a niche and the filters; a user is matched on as
  many as the plan allows, the oldest first.
- `/tariff` pays in Telegram Stars, and through Heleket in crypto; without
  either, a stub that admins can pay with a test button. A plan ends back on
  Free, with a reminder the day before.
- `/plan <user> <plan> [days]` gives a plan by hand.

**Acceptance**

- [x] A payment extends the plan once, however often its status is read.
- [x] Free's cards wait two hours and stop at three a day; a payment sends
      the held ones at once.
- [x] A profile past the plan's number is kept and gets nothing.
- [ ] A real Heleket invoice paid end to end — waits for the keys.
- [ ] A real invoice in Stars paid end to end, and given back with `/refund`.

## M7 — Team: a feed into a group

The owner set it on 2026-11-20; how it works is in
[billing.md](../billing.md#team-a-groups-plan) and
[bot.md](../bot.md#team-a-feed-into-a-group), and what was decided along the
way in [decisions.md](decisions.md#team-a-feed-into-a-group).

- Team: up to five profiles, every card at once and with no limit, into a
  Telegram group; $49 / $129 / $490 for 1 / 3 / 12 months, per group, paid
  by the group's owner; no trial. The owner's own plan is apart.
- Bought in `/tariff` → «Team для группы»; the payment gives a one-time
  `t.me/<bot>?startgroup=<token>` link that binds the group it adds the bot
  to. Added without one, the bot says how in the group.
- The group's feed is set up in the owner's DM («Мои группы»), by the owner
  and the group's admins; `/settings` in the group says who and where.
- A group's card has «Беру»: the first tap takes it, the card shows who to
  everyone, and only who took it lets it go.
- The bot removed from a group, or its right to write taken, stops the feed
  and tells the owner; a group made a supergroup moves to its new id.
- `/users` and `/stats` have a line for the groups, `/user` the owner's
  groups, `/plan <chat id> team [days]` gives one by hand.

**Acceptance**

- [x] A group is bound by its link, once; added without one, it is told how.
- [x] The bot removed from a group sends nothing more there, and the owner
      is told; let back, the feed goes again.
- [x] A group made a supergroup keeps its feed, its queue, its cards and its
      «Беру» under the new id.
- [x] Of two «Беру» at once, one wins; let go, another can take it.
- [x] Team paid once under the stub by an admin; its end stops the group's
      feed and tells the owner and the group.
- [x] A group's chat is sent no faster than one message in three seconds.
- [x] A group's profile and its owner's are apart; another's group's button
      is answered «уже нет».
- [ ] Bound in a real group, with a real «Беру» tapped by two people —
      waits for a deploy.
- [ ] Forum topics — postponed.

