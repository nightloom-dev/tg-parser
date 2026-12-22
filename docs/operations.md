# Operations

## Setup details beyond the basics

`DRY_RUN=1` (any value but empty, `0` or `false`) is shadow mode: everything is
read, judged and stored, but cards, card edits, the recap and alerts go to the
log instead of Telegram. Commands still answer, and `/status` shows it on top.

The models are `MODEL_CHEAP` and `MODEL_SMART`, one for each stage. Each is
one model on `LLM_BASE_URL`, as it always was, or a
chain of free models with a paid one behind them — see
[models and providers](llm.md#models-and-providers). Before trusting a new model with
the posts, `scripts/llmprobe.py` tries it.

> **Upgrading from the Telegram-only version:** the first start migrates the
> `seen` and `stats` tables from Telegram-shaped keys to `(source,
> external_id)`, carrying every existing row over. Nothing is replayed into the
> feed and yesterday's numbers survive. It runs once, automatically — but take a
> copy of the database first, as with any migration
> (`sudo systemctl start tgparser-backup`, see [Backups](#backups)).

> **An `.env` from the team's feed** may still set `SCORE_TIERS`, `SCORE_MIN`,
> `SCORE_TIMEOUT`, `MODEL_SCORE`, `VACANCY_CHECK`, `REPLY_TIERS`,
> `REPLY_TIMEOUT`, `REPLY_MAX_CHARS`, `MODEL_REPLY`, `PROFILE_DIR`,
> `LLM_HEDGE_AFTER` or `DROP_REASONS` (every reject reason is dropped now, and
> a vacancy is a section of the feed, not a reason). Nothing reads them any
> more (`config.REMOVED`): the start
> logs one warning naming the ones it found, rather than stop over lines that
> do nothing, and they can be taken out at leisure.

## Deployment

`deploy/tgparser.service.in` is a template, not a unit: `scripts/deploy.sh`
renders `@WORKDIR@`, `@UV@` and `@HOME@` out of the checkout it is run from and
installs the result. Nothing is copied by hand and nothing needs editing when
the checkout does not live where the repo guessed, so first run and every run
after it are the same command on the VPS:

```bash
./scripts/deploy.sh
```

It pulls, `uv sync --frozen`s, runs the self-check, reinstalls the unit and
`daemon-reload`s **only if the rendered unit changed**, restarts — a
graceful stop, which lets the cards in the air land first ([the
outbox](bot.md#users-setup-settings-and-who-gets-cards)) — and watches the
service for twenty seconds to confirm the process stayed up — a bad `.env`
otherwise hides behind `Restart=always`. The unit is `active` from the fork,
while the bot reads its settings only after some four seconds of imports and
dies of a bad one after that, so the check waits out the import, a crash and
the ten-second `RestartSec`, and then fails unless the service is active on
the same process with no restart in between (`MainPID`, `NRestarts`), printing
the journal. A crash later than that, such as a login that times out, is not
caught. A failing self-check stops the deploy before the new commit is
started, so a broken commit never reaches the running bot. `SERVICE=` names
the unit (`tgparser` by default); it is no way to a second bot, whose unit would
read this checkout's `.env` and database. `SKIP_PULL=1` redeploys the working
tree as it stands without fetching. Once the bot is up on the new commit, the
deploy renders, installs and enables the daily backup's timer the same way
(`deploy/tgparser-backup.*.in`, [Backups](#backups)); `SERVICE=` names it too,
and its copies.

**One bot per database.** Two processes on one database would both send every
card and both read every post, and two Telegram clients on one `TG_SESSION`
can get it revoked. So the bot holds an exclusive lock on `DB_PATH` + `.lock`
(`tgparser.db.lock`, beside the database) for as long as it runs, and a second
start on the same database — `python -m src.tgparser` typed on the box next to
the unit, a second unit on the same checkout — exits at once, saying so,
before it opens anything (`__main__._only_one`). The lock goes with the
process however it ends, so a crash or a SIGKILL leaves nothing to clean up. A
second bot needs a checkout of its own with its own `.env`: its own
`BOT_TOKEN`, `TG_SESSION` and `DB_PATH`. Another machine with a copy of the
production `.env` is not caught: never run one. `scripts/replay.py dump`
refuses the bot's `TG_SESSION` while a bot holds that lock (run it from the
checkout), as `scripts/dump_all.py` does while the unit runs; both take a
second session as `TG_DUMP_SESSION`.

Those three paths are rendered rather than written into the repo because each
one fails quietly when it is wrong. sed writes them into the units, so a
checkout, `uv` or `HOME` whose path holds `|`, `&`, `\` or a line break is
refused before the pull, as is a `SERVICE=` with anything but letters,
digits and `_.@:-`, which names files installed under `/etc/systemd/system`. A `WorkingDirectory` pointing at a checkout
that is not there resolves the default relative `DB_PATH` beside a database that
does not exist, so the bot starts clean and simply never finds anything; a
missing `EnvironmentFile`, or an `ExecStart` naming a `uv` that was installed
somewhere else, makes systemd refuse to spawn the process at all — which under
`Restart=always` is an invisible loop of ten-second failures rather than a
crash anybody notices.

A deploy that fails after the pull — `uv sync`, the self-check, or a bot that
did not stay up — rolls back before it exits non-zero: the checkout goes
back to the commit the deploy found (`git reset --keep`, so a change made by
hand on the box is kept, or the reset refuses and says so), the venv is
synced to it again, the unit re-rendered from it, and the bot restarted onto
it and watched the same way. Left on the rejected commit, the next restart of any kind — a
crash under `Restart=always`, an OOM kill, a reboot — would start it, on a
venv `uv sync` had already replaced under the running process. After a failed
self-check the bot is restarted only if it was running, so one stopped by hand
stays stopped. With `SKIP_PULL=1`, or nothing new pulled, there is no earlier
commit to go back to, and the deploy only fails. The next push to `main`
deploys again from the commit it went back to. To go back by hand to a commit
of your choice: `git reset --keep <sha> && SKIP_PULL=1 ./scripts/deploy.sh`.
The self-check holds the deploy to all of this, the watch, the rollback, the
frozen install and the unit's backoff below: it runs `deploy.sh` in a
throwaway checkout one commit behind its remote, against stand-ins of `uv`,
`sudo`, `systemctl` and `sleep` that touch nothing, through a good commit and
each way of failing, and reads the units it renders (`tests/test_ops.py`).

The deploy is the one step that installs packages, from the lock as committed
(`uv sync --frozen`); the self-check and the unit run on that install as it
is (`uv run --frozen --no-sync`). A plain `uv run` checks the lock against
`pyproject.toml` and, when they disagree, re-resolves it from PyPI — at every
start of the service, as root, and a start without the network then fails —
and rewrites `uv.lock` in the checkout, which the next `git pull --ff-only`
refuses. Run anything by hand on the box with `--frozen` for the same reason.
CI installs with `uv sync --locked`, so a `pyproject.toml` changed without
`uv lock` is a red run before it reaches `main`.

A bot that keeps failing at start — a revoked token, no network at boot, an
exception out of a loop — is restarted with a growing pause: 10 s after the
first crash, then about 20, 40, 80 and 150 s, then every 5 minutes for as long
as it lasts (`RestartSteps=5`, `RestartMaxDelaySec=300`). Every 14 s it was
thousands of connects of the reader account and mailbox logins a day, which is
how an account gets flood-limited or a mailbox locked; now it is under three
hundred, and the service is never given up on, so it comes back by itself
once the cause is gone. The pause follows the unit's `NRestarts`, which a
start by hand — every deploy is one — sets back to nought. Those two settings
need systemd 254 or newer (`systemctl --version`); an older one logs
`Unknown key name` for them at `daemon-reload`, ignores them, and restarts
every ten seconds as before.

The repo is private, so `git pull` asks for credentials. The script leaves that
to git itself: run by hand, git prompts for the username and token, hides the
input, and stores nothing. Bake the username into the remote once to be asked
for the token only:

```bash
git remote set-url origin https://nightloom-dev@github.com/nightloom-dev/tg-parser.git
```

The password prompt wants a personal access token (classic with `repo`, or
fine-grained with `Contents: Read-only`), not the account password.

### Continuous deployment

Every push to `main` deploys itself: `.github/workflows/deploy.yml` sshes into
the VPS and runs `./scripts/deploy.sh` there. The script's output is the run's
log and its exit code the run's colour, so a failed self-check or a bot that did
not stay up is a red run and an email, not something found a day later. The
Actions tab can start a run by hand (`workflow_dispatch`) to redeploy without a
new commit. Runs never overlap: a push that lands mid-deploy waits for it.

Nobody is at a terminal during those runs, so the token prompt above is off and
the pull has to authenticate by itself. A read-only deploy key does that, and is
the safer credential to leave on the box:

```bash
ssh-keygen -t ed25519 -N '' -f ~/.ssh/tgparser_deploy -C tgparser-vps
git remote set-url origin git@github.com:nightloom-dev/tg-parser.git
git config core.sshCommand "ssh -i ~/.ssh/tgparser_deploy -o IdentitiesOnly=yes"
```

Add the public key under the repo's Settings → Deploy keys **without** write
access, then run `./scripts/deploy.sh` once by hand: the first pull is where ssh
asks to trust github.com's host key, and with nobody at the terminal later it
would refuse instead. Never put a token in `.env`: that file is loaded into the
bot process wholesale via `EnvironmentFile`, and a classic PAT grants write
access to every repository you own.

The runner gets in with a second key, generated anywhere and good for nothing
but a deploy:

```bash
ssh-keygen -t ed25519 -N '' -f gha_deploy -C github-actions
```

Its public half goes into the deploying user's `~/.ssh/authorized_keys` on the
VPS, pinned to the script:

```
command="/path/to/tg-parser/scripts/deploy.sh",restrict ssh-ed25519 AAAA... github-actions
```

`command=` runs the deploy whatever the client asks for, and `restrict` turns off
the shell, forwarding and the pty, so a key leaked out of GitHub can redeploy
`main` and do nothing else. The private half and the rest go into the repo's
Settings → Secrets and variables → Actions:

```bash
gh secret set VPS_SSH_KEY < gha_deploy
gh secret set VPS_HOST --body <host>
gh secret set VPS_USER --body <user>
gh secret set VPS_KNOWN_HOSTS --body "$(ssh-keyscan -p <port> <host>)"
gh secret set VPS_PORT --body <port>   # only when sshd is not on 22
```

`VPS_KNOWN_HOSTS` pins the VPS's host key, so the runner refuses anything else
that answers on that address — scan it from a machine that already trusts the
VPS. Delete `gha_deploy` once it is stored. sshd has to accept the runner from
anywhere, since GitHub's runners do not have fixed addresses.

The script `sudo`s to install the unit and restart the service, and over ssh
there is nothing to type a password into: deploy as root, or give the deploying
user `NOPASSWD` for `systemctl`, `install` and `journalctl`. `install` as root
writes any file, so the second is root-equivalent too — it only saves the key
from being root's.

## Watched from outside

Every alert and the daily recap go out through the bot itself, so the
failures that matter most are the ones it cannot tell: the process dead or
crash-looping, the VPS or its network down, the event loop wedged, the token
revoked, Telegram out of reach. With `HEARTBEAT_URL` set, the bot requests
that address every `HEARTBEAT_EVERY` seconds (300) while it is well, the
first right after the start, and a monitor that expects the requests alerts
its owner when they stop (`delivery/heartbeat.py`). Unset, nothing is
requested and nothing starts.

Well means, and only means:

* **the loop turns** — the request is made from the bot's event loop, so a
  dead process, a wedged loop, a box or a network that is down send none;
* **Telegram answers the bot** — `getMe` with its token, before each request:
  a revoked token or a Telegram out of reach is a bot that can neither deliver
  nor alert, and only a silence can say so;
* **the outbox moves** — with a message due, something went out in the last
  ten minutes (`OUTBOX_LATE`): a sender that stopped, a database that refuses
  writes, requests that hang. Nothing to send is well, however long;
* **no source crash-loops** — none switched on is the one the supervisor
  alerts about (`🚨 Источник … не держится`: a run of crashes and no clean
  cycle since), so that alert is heard of even when it cannot get out.

Left out on purpose: a model provider that is down holds the queue by design
and is alerted by the bot, and a site a source reads that is down is that
source's to report. Counted here, the monitor would go red with every outage
elsewhere, and soon be ignored. A source not worth the alarm is switched off
with `/off`, which ends its part in this.

Setting it up on [healthchecks.io](https://healthchecks.io) (free for one
check like this; any monitor that alerts on missing requests will do):

1. Add a check with the period `HEARTBEAT_EVERY` (5 minutes) and a grace of
   10–15 minutes — a deploy's restart, or a slow `getMe`, fits in it.
2. Under the project's integrations, keep e-mail (on by default) and add
   whatever else should wake somebody; not this bot, which is what is down.
3. Put the check's ping URL into `.env` as `HEARTBEAT_URL` and restart the bot
   (`./scripts/deploy.sh`, or `sudo systemctl restart tgparser`). The check
   turns green at once.

When no request comes within the period and the grace, the monitor marks the
check down and alerts by every integration; it alerts again when requests come
back. Why the bot withheld them is one log line when it starts and one when it
ends — `heartbeat: withheld, …` and `heartbeat: the bot is well again` — in
`/logs` or `journalctl -u tgparser | grep heartbeat`; a monitor the bot cannot
reach is logged the same way. The address is the check's only key: whoever has
it can keep the check green, so it is never logged or shown, and it belongs in
`.env` alone.

## Backups

**What.** The whole database, `DB_PATH` (`tgparser.db` in the checkout):
the users, their settings and profiles, their plans and `paid_until`, the
payments, the Team groups, the outbox, the journal, the platforms' own tables
— everything the bot knows. Not `.env`: the bot token, `TG_SESSION`, the
Heleket and mail keys are on the same disk, and belong in a password manager
as well; `TG_SESSION` can only be minted again with the reader account's
phone (`scripts/login.py`).

**When.** Daily at 01:17 UTC (04:17 in Moscow), by `tgparser-backup.timer`,
which `scripts/deploy.sh` renders from `deploy/` like the bot's unit and
installs and enables beside it, once the bot is up on the new commit. A day the
box was off at that hour is copied when it is up again. To take a copy now —
before a migration, say — `sudo systemctl start tgparser-backup`;
`systemctl list-timers tgparser-backup.timer` says when the next is due, and
`journalctl -u tgparser-backup` what each said.

**How.** `scripts/backup.py` copies the database with SQLite's backup API, on
a read-only connection: what is committed, the `-wal` included, and nothing of
a write in progress, while the bot runs and writes, and never a write to the
bot's database. The copy is written beside its final name, as a new file of
its own: anything already at that name, a link included, fails the run and is
left as it is, and nothing is given to the checkout's owner through a link.
It is checked with
`PRAGMA integrity_check`, and only if that says `ok` named after the bot and
the UTC date and time, `<SERVICE>-<…>Z.db` (`tgparser-20261121T011700Z.db`),
synced to the disk, one file without a `-wal`, readable by its owner alone:
the deploying user's, the owner of the checkout, as are the folders made for
it, even while the bot and its backup run as root.
Then this bot's copies beyond the newest `BACKUP_KEEP` (14) are removed;
nothing else in the folder is touched, and a run that failed removes nothing.
It fails, saying why, when the database is not where `DB_PATH` says or is
empty, when the copy does not check out, the disk is full, or
`BACKUP_COMMAND` fails: the unit is then `failed`, in `systemctl --failed`
and the journal. The unit runs as the bot does — the same checkout, `.env`
and user, which can open the database's `-wal` — under a lower CPU and disk
priority: as root while the units have no `User=`, and the day the bot's
unit gets one, the backup's gets the same.

**Where.** `BACKUP_DIR`, by default `~/<SERVICE>-backups` of the deploying
user (the units' `HOME`): `~/tgparser-backups`. A folder in the checkout is
refused: whatever takes the database there — a `git clean -fdx`, a checkout
deleted and cloned again — would take the copies with it. Fourteen copies
take fourteen times the database (`du -sh ~/tgparser-backups`).

**Two bots on one box.** A second bot, from a checkout of its own deployed
with `SERVICE=<other>`, gets `<other>-backup.timer` and copies named
`<other>-<…>Z.db` in `~/<other>-backups`: the unit passes `SERVICE` on to the
script (run by hand, give it the same). Each bot names, keeps and prunes its
own copies only, in one `BACKUP_DIR` as in two, so two timers that fire in
the same second do not collide, and neither's restore can pick the other's
database.

**Off the box.** A disk that dies takes the copies beside it, so the step that
takes them away is a setting: `BACKUP_COMMAND`, run after each copy through
`sh`, with the copy's path as `$1` (and in `BACKUP_FILE`). Unset, nothing
leaves the box. Its failure fails the run, and the copy stays here; its words
are never repeated in what the script says, since they may carry a key, and
what it prints goes to the journal. It runs as the bot does, with `HOME` the
deploying user's — rclone reads its configuration from there; ssh, its keys
from the home of the user it runs as. Of the environment, though the unit
loads the whole `.env`, it sees only `PATH`, `HOME`, `LANG`, `SERVICE`,
`BACKUP_FILE` and the names that begin with `BACKUP_`, `RCLONE_` or `AWS_`:
none of the bot's keys, which an uploader's debug output or crash report
could carry off. A key the command needs goes into `.env` under such a name
(`RCLONE_CONFIG_<REMOTE>_…`, `AWS_ACCESS_KEY_ID`), or into the tool's own
configuration in `HOME`. For example:

```bash
BACKUP_COMMAND='rclone copy "$1" offsite:tgparser-backups'   # an rclone remote: S3, B2, …
BACKUP_COMMAND='scp -q "$1" backup@other-host:tgparser/'
```

To hear of a backup that stopped being made or leaving the box, end the
command with a ping of a second monitor check whose period is a day (see
[Watched from outside](#watched-from-outside)):
`… && curl -fsS -m 10 --retry 3 https://hc-ping.com/<its uuid>`.

**Restore.** As the deploying user, root or not: stop the bot, put the copy
in the database's place, start it.

```bash
sudo systemctl stop tgparser                 # every write stops with it
cd /path/to/tg-parser                        # or the folder of DB_PATH, if it is absolute
ls ~/tgparser-backups                        # the newest copy is last
aside=~/tgparser-replaced-$(date +%F-%H%M%S) # this restore's own folder
mkdir "$aside" && mv tgparser.db* "$aside"/  # the database, and its -wal, -shm and .lock
cp ~/tgparser-backups/tgparser-20261121T011700Z.db tgparser.db
sudo systemctl start tgparser
```

The database replaced goes into a folder of this restore's own, named for
when it was made: a second restore never writes over the first one's, which
may be the only record of what was paid between that copy and that restore.

Only `systemctl` takes `sudo`: the copies and the checkout are the deploying
user's, and the copy put back is theirs, which a bot run as root reads and a
bot run as that user (`User=` in the units) owns. Not `sudo cp`: as root it
puts back a copy readable by root alone, and a bot that runs as another user
cannot open it. A `DB_PATH` in a folder that is not the deploying user's
takes `sudo` for the `mv`, and the copy goes in as the bot's user's:
`sudo install -m 600 -o <the bot's user> <the copy> <DB_PATH>`.

For a bot deployed with `SERVICE=<other>`, read `<other>` for `tgparser` in
the unit, the folder and the copy's name. The `-wal` and `-shm` go with the
database they belong to: a `-wal` left beside the copy would be played into
it at the start, and break it. A copy that is only off the box is fetched
back first (`rclone copy offsite:tgparser-backups/<name> ~/tgparser-backups/`).
The start runs the migrations on the copy as on any database. What happened since the copy is
gone: users who came, settings changed, the cards sent — and payments. An
invoice paid since is not in `payments` and is settled by nobody: find it in
Heleket's cabinet — or, in Stars, in the bot's balance in @BotFather — and
give the plan with `/plan`. The invoice numbers made
since the copy are issued again, so a payer who writes about «№57» may mean
a №57 that `/user` now shows as somebody else's: find a lost payment in
Heleket by its order id, `tgparser-<number>-<unix time it was opened>`, not
by the number alone; the `payments` of the database set aside still has the
row as it was. Posts read since may come again as cards. The self-check
restores a copy this way and starts the store on it (`tests/test_ops.py`).

## The journal

The queue forgets a post the moment it has a verdict, and `stats` keeps only
numbers. So until the journal, a post stage 1 threw away left nothing behind —
not its text, not which model said no, not under which prompt — and an order
lost to a gate could only be found by going back to the chat by hand.

The `journal` table keeps one row per post, whatever became of it:

| Column | What it holds |
|---|---|
| `outcome` | where it ended: see below |
| `reason` | stage 2's reject, or why a source skipped it |
| `post` | the post: text, link, author, time, `about` — without the platform's raw payload, and without its context, which is other posts' rows |
| `stage1` | the model that answered, the prompt's version, which batch, its size and the post's place in it; `fallback` when stage 1 could not answer and passed the batch through, `struck_out` when it kept failing on this post alone |
| `stage2` | the model, the prompt's version, the preceding messages it was shown, and the answer as parsed: `is_order`, `section`, `reject`, the verbatim `evidence` (`dev_evidence` in older rows), the tier and the fields; and `raw`, the answer as the model wrote it, before the code read its reason, section and niches (none in older rows) |
| `dup` | the order it was folded into, `hash` or `fuzzy`, and the ratio it cleared |
| `score`, `reply` | older rows only: what an older version asked a model about a new order after stage 2. Nothing is asked after stage 2 now, and nothing is written here |
| `card` | where the card went: how many readers — DMs and Team groups — have it or are owed it (`dms`; `topics`, the group feeds an older version posted into, is always 0 now), `held` when it was sent to nobody on purpose (`doubtful`: tier B), and `dry_run`. `order` says the order was stored; none of either and no `held` is a card nobody saw |
| `tries`, `note` | attempts without a verdict, and the last error |

| Outcome | Meaning |
|---|---|
| `skipped` | a source turned it away before the queue: a Telegram message with no text (`no_text`; the media type in `note`, and `album:<id>` for a picture whose caption may sit on another message of its album), a forum letter whose subject reads as a contractor's (`self_promo`) or that names no topic, a subreddit post new by its id and no news (`before_added`, `listed_late`, or `too_old`, a loss, counted and alerted — [which is which](reddit.md#a-read)), a job board's listing up before the board was first read (`before_added`), listed by the board only once too old, under a date before a clean read that did not show it (`listed_late`), or shown too late to read after the board could not be read (`too_old`, a loss, counted and alerted), one Reddit hid when it was read (`removed`; why in `note`: `removed` or `deleted`, and from the archive `reddit` for the spam filter, `moderator`, …; the row turns `queued` if it is shown later). Once per post, and never for one the claim ledger shows was read |
| `queued`, `passed` | waiting for stage 1, or through it and waiting for stage 2 |
| `stage1` | stage 1 said no |
| `not_order` | stage 2: nobody offering work at all |
| `rejected` | stage 2: a reject reason (`reason`); in older rows also `title_only`, a staff vacancy that was only a title |
| `empty` | older rows only: stage 2 called it an order and filled in nothing to identify it by, and the post was dropped. Such a post is an `order` (or a `dup`) now, its card made of its own text, and `note` says so |
| `unparsed` | stage 2 struck out on it; still tried every 6 hours |
| `dup` | folded into an order already sent |
| `order` | a new order; `order_id`, and the tier in `stage2` |
| `hidden` | older rows only: a new order an older version's filter stored with no card; why in `note` |
| `blocked` | its author was blocked with «Блок» or `/block`: stopped at the sink, or dropped on its way through the pipeline; the key in `note` |
| `gave_up`, `unreadable` | a week in the queue without a verdict, or a queued row that could not be read back |

A post handed to the pipeline ends in one of `stage1` … `unreadable` (`blocked` among them), or is
still in `pending`; the self-check holds the pipeline to that through a
provider that fails at random and three restarts. The prompt's version is a
hash of its text, so the same post read before and after an edit says what
the edit did; the `prompts` table keeps the text behind every version a model
has answered under — an older stage 1's depended on `DROP_REASONS`, and the
catalog of niches is written into stage 2's, so the repo alone cannot say. Rows are kept `JOURNAL_DAYS` (14) after their last write — a
claim is kept 7 — and `0` keeps none; a row is never swept while its post is
still queued. A write the database will not take is logged and costs the post
nothing.

`scripts/dump_all.py` writes the whole of it to `journal.jsonl`, the prompts
to `prompts.json`, and with `--hn`, `--mail` and `--reddit` checks those
feeds the way it checks every chat (Reddit's in the Arctic Shift archive, which has
nothing after 2026-12-17): each post the platform shows now, with
what production did with it — `missed` is one nobody read (the script's
docstring has the rest). The job boards have no such check: a board shows only
its latest listings, which `scripts/boardprobe.py` reads, and what it no longer
shows nobody can ask it for. On the box,
`sqlite3 tgparser.db "SELECT outcome, reason, COUNT(*) FROM journal GROUP BY 1, 2"`
is the funnel with names on it.

## Testing the gates

`scripts/eval.py` measures what the journal can only show after the fact: how
many real orders the gates let through. It reads a labelled set — capture rows,
or rows of `journal.jsonl`, with a `label`: `order`, `vacancy`, `not_order`,
`doubtful`, or the stage-2 reason a post should be turned away with — and asks each stage about
every labelled row, so a stage-1 miss does not hide what stage 2 would have
said. A row without a label is context: a chat capture can be labelled here
and there and keep its conversation.

```bash
uv run python scripts/eval.py evals/hard_cases.jsonl
uv run python scripts/eval.py evals/*.jsonl --each-model --runs 3 -o report.json
```

It prints, per configuration, the orders through stage 1, through stage 2 and
end to end, the non-orders let through, the reject reasons that matched, the
cards filed in the niche their row names, and every lost order with the stage
and model that lost it. A call that errs or
times out (`--deadline`), and a stage-1 batch the model never answered, are no
verdict and counted apart — they say nothing about the prompt. `--each-model`
asks each link of the chains on its own, since in production whichever is up
answers; `--runs` repeats it and flags the posts whose verdict moves;
`--shuffle SEED` reorders the stage-1 batches, each post keeping its context;
`--min-recall 0.95` exits 1 below that, or when nothing could be measured, for
holding a prompt edit to a number. A row is labelled `order`, `vacancy`,
`not_order`, `doubtful` or one of stage 2's reasons. A `doubtful` row is an
offer of work with nothing to quote but its role («need a web developer,
paid»): stage 2 leaves it in tier B, which reaches nobody, so no card is
expected and a tier-A card is counted as a non-order let through. An `order` and a `vacancy` are
expected as a card of their own kind — an order read as a vacancy, or the
other way round, is a miss, since it reaches the wrong readers; a vacancy
whose post is `title_only` is expected as a card too. A tier-B card counts as
no delivery, since the bot sends it to nobody: an `order` read as doubtful is
a miss, and a reason is expected to get no card. An `order` or a `vacancy`
may also carry `niche`, the catalog key of its niche or a list of them: a card
counts as rightly filed when stage 2 put it in every one, another niche besides
being no fault, and a key the catalog lacks stops the run. Beside it, `not_in`
names the niches it must not be filed under, where a model is known to reach
for them — `["dev"]` on a render made in Blender: a card filed under one of
them is filed wrong, and listed apart, «filed under a niche it is not in»,
since it reaches readers it is not for. It may carry
`only_from` too, the regions (`facts.REGIONS`) the post takes performers from,
`[]` for one anyone may take: read right only when stage 2's are exactly
those. A misreading that keeps the card from users it was for — a region where
`[]` was labelled, or fewer regions than labelled — is the miss that matters,
a lost order: it is counted on a line of its own, «only_from keeping a card»,
and listed apart from one read wider, which only sends a card too many. A LinkedIn row
written before posts carried that key is read as `title_only` all the same
(`capture.posts`), so a week's journal replays the way the bot reads it now,
and a row of `dump_all.py`'s `mail.jsonl` for a letter that made no post — a
source and a verdict, no `external_id` — is skipped, so the file replays whole,
down to `replay.py`'s table of verdicts at the end.
`tests/test_eval.py` loads the seed set the way a run does, so a label the run
would refuse is caught by the self-check, and checks that the set still has an
order and a vacancy in every niche.
What an answer means for delivery is read through `pipeline.stage_2_outcome`,
the same function the pipeline uses.

`evals/hard_cases.jsonl` is a seed: the edge cases the gates are most likely
to get wrong — an order at the end of a long post, past stage 1's 1500
characters; one split across two messages; automation for a team outside the niches;
project work paid monthly; a digest with one real order in it; design and video
orders and vacancies in Russian and English, a paid test task among them;
3D orders and vacancies beside the code that looks like them — renders and
game models in Blender, 3ds Max or Unity, a model for 3D printing, against a
Blender add-on and a three.js viewer, which are development; a
job board's post of one opening, which ends with the board's own line; an
order whose task models quote in another case than the post has it; who may
take the work — "US-based freelancers only", "EU residents only", «только
кандидаты, проживающие в РФ», "must reside in CA or TX" (two states, not
Canada), several places at once («из Европы или Америки», "the US, the UK or
Canada"), and beside them what is no condition: a US client hiring worldwide,
a time zone to overlap with, US hours in PT, «желательно», самозанятость, an
office abroad, ТК РФ, «только граждане РФ», a LinkedIn listing's "United
States (Remote)", "except US persons", «кроме РФ и РБ», «релокация из РФ», a
Russian bank card, a US bank account, «русскоязычные»; and
what no feed carries — SMM and copywriting, a designer's and an editor's
self-promo, a course on editing, a free test task, work for a portfolio or for
equity, a post whose work is already taken — each with a `note` on why it is
labelled so. Real ones belong next to it: the orders the
journal shows as rejected, once somebody has read them.

## Tests

```bash
uv run python test_pipeline.py              # every check: the gate
uv run python test_pipeline.py dedup        # only checks whose name or module contains "dedup"
uv run python test_pipeline.py test_hn.py   # one module
```

`test_pipeline.py` is only the runner: it sets the environment up (a fake bot
token, an in-memory database, no provider keys) before anything imports the
project, and drops every other setting `.env.example` names, so a shell that
sourced the production `.env` neither changes what the checks see nor has the
walk open a real Heleket invoice; a check runs that preamble, and
`scripts/screens.py`'s copy of it, with such a shell's settings set
(`tests/test_ops.py`). Then it collects every `test_*` from the
`tests/test_<area>.py` modules and runs them sorted by name across all of them
— the order they always ran in, since they share one database and some read what an earlier one left.
Shared fakes and fixtures live in `tests/helpers.py`. Two checks with the same
name in different modules stop the run before it starts, and so does an
`async def` check, which the runner would otherwise count as passed without
running it. A filtered run is a shortcut while working; only the full run is
the gate, since a check run alone can miss the state it relies on
(`test_overlap_prefilter_is_what_actually_separates_orders` needs the dedup
checks before it). The modules refuse to be imported against anything but an
in-memory database.

GitHub Actions runs it on every push and pull request (`.github/workflows/test.yml`);
the deploy runs it again on the VPS before it restarts anything.

Every other check wires the hooks it needs by hand, so the start itself has a
check of its own (`tests/test_ops.py`): `__main__.main` as the unit runs it,
with every platform under `sources/` loaded and validated, up to the event
loop. Each hook the core and the bot declare as a `Callable` has to be wired,
`/add` and `/remove` have to reach the source with their own verb, and every
loop and one supervised reader per source have to be handed over to run. A
hook added the same way is held to it without the check naming it.

### The screens, all of them

`tests/test_ux.py` holds every screen to the same bar at once. Its `walk()`
is one long session with the bot through the real dispatcher, in a scratch
database of its own: a new user's setup by the longest path and the shortest,
the odd turns (a tap with nothing chosen, an old button, a command before
setup), every part of `/settings`, the commands, a card of every kind and its
buttons, `/me`, and what the owner reads about the users. Everything shown —
a message, its buttons row by row and where the links lead, the answer to a
tap and whether it was a window, whose chat it was and the state their feed
was in — is one `Shot`, and the checks read the list, so a rule holds for a
screen nobody wrote a check for. A new screen or command is added to the
walk. The rules it holds every screen to:

* a message is balanced HTML within Telegram's limit, a button's data within
  64 bytes, and a label fits its row — 16 characters two to a row, 10 three
  to a row (`ROOM`);
* no answer in a DM is a dead end: a keyboard under each, the setup for
  whoever has no feed, the settings and the feed's switch for whoever has;
* the feed's state reads the same on every screen — said first when it is
  off, a stop over a pause, and the switch pointing the other way;
* the setup is «Шаг N из 3» whatever is chosen and seven taps at its
  shortest; a filter is left by one button;
* a tap that leaves the screen as it was says why; a toast is one line
  without a full stop, a window a sentence;
* a card reads the same way whatever the post: title, section and pay, one
  line with the place and the time with its zone, the button opening the
  copy anybody can, a closed chat said to be one, no link named by a number;
* the words: what the bot never writes (`NEVER`), «$1 000» and «11%», a
  refusal naming the command that helps — over the walk and over every
  string of `texts.py`, so the words the walk does not reach are held too;
* the owner's numbers add up: the setup's stops and the finished make the
  new users, and a share is said only of `MIN_BASE`.

```bash
uv run python scripts/screens.py -o screens.md   # the same walk, written out to read
uv run python scripts/screens.py --lang en       # and as someone reading the bot in English
```

The checks cannot tell whether a screen reads well; a person can. Read the
file before and after a change to a text, a button or a screen. It needs no
secrets and sends nothing: a placeholder token and its own database, forced
whatever `.env` says, and every other setting dropped the way the runner drops
it.
