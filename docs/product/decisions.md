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

## Taken during implementation

<!-- Agents: append below, one bullet per decision, newest last. -->
