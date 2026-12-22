# sources/

One package per platform. What a source owes the core, field by field, is in
[sources.md](../../../docs/sources.md); each platform's own doc is below.

## A platform is a package

- `<name>/adapter.py` exposes `build()`, which returns the source. Adding a
  platform is that package plus its name in `SOURCES`; `registry.load` imports
  it at startup, and nothing in `core/` names a platform.
- `<name>/store.py` holds the platform's own tables — chat list, cursors,
  ledgers — as a `SCHEMA` that `install()` passes to `store.apply_schema`,
  called once from `build()`. Platform state never goes into `core/store.py`.
- The source has `name`, `validate()` (fail fast on its own settings: a host
  that does not read it must never need them), `titles()` and `run(sink)`,
  which reads forever and hands over each post as a `core.models.Post`.
  Optional, from `core/registry.py`: `describe()`/`legend()` for `/list`,
  `vitals()` for `/status`, `letters(n)` for `/mail`, `add`/`drop`/`owns` for
  `/add` and `/remove`.
- `sink(post)` writes the claim ledger and returns `False` for a post handed
  over before. Move a cursor only once the sink has the post; when unsure,
  read again and let the ledger drop the repeats. A post turned away before
  the queue goes to `pipeline.skipped`, so the journal still has it.
- Call `registry.beat(name)` after every clean cycle and count platform-wide
  numbers with `store.bump_platform`. `registry.supervise` restarts a source
  that raises, with backoff, and nothing else goes down with it.
- `run` is cancelled by `/off` as well as by the process stopping, and `/on`
  calls it again in the same process: however it ends, cancelled or crashed,
  close what it opened (a connection, a client, a thread's hold on one), so
  the next run starts clean and nothing reads on while the platform is off.
  A source that reads past what it can reach after a long stop counts and
  alerts what it skipped, as Reddit and HN do, and keeps the alert until an
  admin got it: `notify.alert` says whether one did, and `notify.Owed` keeps
  what reached nobody for a later read, at its own pace (`notify.AGAIN`).

## Rules

- **The mailbox is read-only:** `EXAMINE` and `BODY.PEEK`; never `STORE`,
  `DELETE` or `CLOSE`.
- **No site whose rules forbid scripts is read:** the n8n and Make forums,
  LinkedIn, Skool, Discord. Their content arrives by mail or not at all.
- **Nothing secret in a log:** tokens, sessions, letter bodies.

## Per platform

| Package | Doc |
|---|---|
| `telegram/` | [reading modes](../../../docs/sources.md#reading-modes-telegram), [the access_hash](../../../docs/sources.md#why-telegram-sources-store-an-access_hash) |
| `reddit/`: `poller.py` reads through Monid (`provider.py`, `monid.py`); `adapter.py` and `arctic.py`, the archive's reader, are off by `REDDIT_PROVIDER` | [reddit.md](../../../docs/reddit.md) |
| `hn/` | [hn.md](../../../docs/hn.md) |
| `boards/` | [boards.md](../../../docs/boards.md) — which boards and why only those |
| `mail/`, `mail/linkedin.py`, `mail/auth.py` (Gmail's DKIM verdict both rest on) | [forum job boards](../../../docs/mail.md#forum-job-boards-by-mail), [LinkedIn job alerts](../../../docs/mail.md#linkedin-job-alerts-by-mail) |
