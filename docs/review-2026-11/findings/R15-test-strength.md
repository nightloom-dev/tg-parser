# R15 — Test strength: do the new checks guard the fixes, and is the gate stable?

Scope covered: every fix commit in `f15ce2c..44f4605` (78, `docs(review)`
excluded), and the two merged while this ran (a600e7c, 476751a; HEAD
1afd488). The 72 (+2) with a non-test diff under `src/`, `scripts/`,
`deploy/` or `test_pipeline.py` were each reverted (`git show <sha> -- … |
patch -R`) in a fresh `git archive` extract and the full self-check run.
Where a revert went red only on a missing name (`AttributeError`,
`NameError`, `ImportError`, a changed signature) or `patch` rejected hunks,
the behaviour was re-broken by hand with the smallest edit that keeps the
names; with mutants of my own on the riskiest new code (outbox hold-aside,
billing late reads / `OPEN_MOST` / `_ran_out`, `store.forget`, mail
`auth.py`, `dedup.apart`, llm `_reason`/`_flag`, `notify.Owed`, the alert's
`_unheard`, the heartbeat, `account.Pace`, `/me`'s `_kept`, `__main__`'s stop
and lock, backups, `deploy.sh`), 109 mutants. 24 of the 25 real survivors
were run again on 1afd488 (all but `ML7`): all still survive. `scripts/deploy.sh` was run against stubs.
Gate stability: 5 plain runs, 37 runs under a moved clock, 5 hash seeds, 7
reorderings, every module alone, dev mode, 6 CPU-starved runs, 3 runs in
2027–2028. Not covered: 6483f37 (dependency bumps: reverting needs another
venv; nothing in `tests/` pins a version), 66eed85 (docs only).

Method, so it can be re-run — scratch scripts in
`/tmp/claude-0/-home-user-tg-parser/07046903-e027-55b9-ab42-9bbcb2d5205c/scratchpad/r15/`:
`bin/mut.sh <sha>` reverts one commit's non-test diff and runs the gate
(`res/summary.txt`, `res/<sha>.log`); `bin/mutants.py spec{1..5}.py` applies
string mutants (`res/mutants.txt`, `REV=` pins the commit); `bin/clockrun.py`
runs the gate with the wall clock moved (`FAKE_AT=<ISO moment>`:
`time.time/time_ns/localtime/gmtime/strftime/ctime` and
`datetime.now/utcnow/today`, `date.today` moved and still flowing, monotonic
not — there is no `faketime` on the box); `bin/shufrun.py` reorders the
checks (`ORDER=reverse|shuffle:N|modules:N`); `bin/stab.py plan_*.py` runs a
plan of these in fresh extracts (`res/stab.txt`, `st/<label>.log`);
`bin/nonroot.py` runs the gate with `os.geteuid()` answering 1000;
`bin/timerun.py`/`bin/clocktime.py` time each check; `deploy/run.sh
<scenario> [deploy.sh]` runs a `deploy.sh` in a throwaway clone against stubs
of `uv`, `sudo`, `systemctl`, `install`, `sleep` and `journalctl`, with a
local remote one commit ahead.

## Summary

| Mutation run | |
|---|---|
| Reverted, gate red on an assertion about the fix | 41 commits (+ a600e7c, 476751a) |
| Reverted, red only on a missing name or rejected hunks → re-broken by behaviour | 21 commits; red on behaviour except the survivors below |
| Reverted, gate green: no check exists | 8c48135, 303b785, efe03fd, 8d86664, a70ee32, da86f2b (R15-001, R15-003) |
| Reverted, green in any clean shell | 2e7ce25 (R15-006) |
| Reverted, red only when the gate runs as root | 7ff82c2 (R15-005) |
| Green, nothing to guard | 76b8798, 1e665d4 (comments only); e97d7ee's hunk did not apply, re-broken by hand: red |
| Own mutants | 109: 75 killed, 34 survived, of which 9 equivalent (see "Checked") and 25 real gaps (R15-002, -003, -004, -007, -001) |

| Gate stability | |
|---|---|
| Plain, 5 × | green, 26.6–27.7 s (4 CPUs) |
| Midnight Moscow crossed at every 4 s of the run (15), month, year, February end (9), UTC midnight and month end (4), EU and US DST (4), control (1) | all green |
| `PYTHONHASHSEED` 0, 1, 4242, 99999, random | all green |
| `python -X dev` (asyncio debug, all warnings) | green; no unawaited coroutine |
| 6 runs at once pinned to 2 CPUs | all green, 44.5–47.8 s |
| Every module alone (33) | all green |
| Reversed, 3 shuffles, 3 module shuffles | 6 of 7 red: R10-008's three, plus one new (R15-009) |
| Clock in 2027-02-28 / 03-28 / 09-01 / 2028-06-01 | green, but 43 s / 52 s / 100 s / 184 s (R15-008) |

No flake found.

## Findings

### R15-001 [P2] The deploy's own fixes have no check: rollback, the 20-second watch, `--frozen`, the start backoff can all be undone with the gate green
- **Where:** `scripts/deploy.sh` (`stays_up`, `roll_back`, the `uv sync` and self-check branches), `deploy/tgparser.service.in`, `.github/workflows/test.yml`; `tests/test_ops.py` reads `deploy.sh` only for its placeholders (`test_the_deploy_renders_every_unit_it_installs`).
- **Category:** tests
- **What:** five fix commits change only the deploy path and add no check: 303b785 (R08-003 [P1], the watch that catches a bot dying at 4–6 s), efe03fd and 8d86664 (R08-005, rolling back a failed deploy, also after `uv sync` fails), a70ee32 (R08-008, `--frozen --no-sync` in the unit, the deploy and CI), da86f2b (R08-010, the start backoff). Each reverted alone leaves the full self-check green, and so do `roll_back() { return; …`, `stays_up() { return 0; …` and dropping the rollback after a failed `uv sync`. 303b785's message says it was "checked against stubs of systemctl/uv/git", but the stubs were not committed. The deploy is what enforces the gate: a regression here is found only by a bad deploy to production.
- **Scenario:** someone simplifies `deploy.sh`, or two branches that both touched it merge, and the MainPID/NRestarts comparison or a `roll_back` call is lost; CI and the VPS self-check stay green; the next bad `.env` deploys green into a crash loop again (R08-003), or a red self-check leaves the rejected commit on disk for the next restart (R08-005).
- **Evidence:** `res/summary.txt` rows for the five commits (`rc=0`); `res/mutants.txt` `X1_rollback_noop`, `X2_stays_up_always`, `X3_no_rollback_after_sync_fail`: `SURVIVED` (on 44f4605 and on 1afd488). The stub harness shows a check is cheap and discriminating (2 s per scenario, no root, no network):
  ```
  deploy/run.sh <scenario>      HEAD's deploy.sh                      f15ce2c's deploy.sh
  healthy                       rc=0 head=B, 1 restart                rc=0 head=B
  selfcheck_red                 rc=1 head=A, restarted on A           rc=1 head=B  (rejected commit left on disk)
  sync_red                      rc=1 head=A, restarted on A           rc=1 head=B
  crash (dies within the watch) rc=1 head=A, "back up on A"           rc=0 head=B  (green into a crash loop)
  crash_both                    rc=1 head=A, "did not stay up" twice
  selfcheck_red_stopped         rc=1 head=A, 0 restarts (a stopped bot stays stopped)
  ```
  HEAD's `deploy.sh` does what its comments say in all six.
- **Fix:** commit the stub harness as a check in `tests/test_ops.py` (bash and git are on CI and the VPS): the six scenarios, asserting exit code, HEAD, restarts and a clean tree; plus a static check that the unit and the deploy run `--frozen --no-sync` and the unit carries the restart backoff keys. Effort: M.
- **Confidence:** reproduced

### R15-002 [P2] A one-character regression in the DKIM trust check would let any domain ending in `linkedin.com` (or in a forum's domain) vouch for a letter, and no check would notice
- **Where:** `src/tgparser/sources/mail/auth.py` (`signed_by`, last line); the cases in `tests/test_linkedin.py:371-386, 434-439` and `tests/test_mail.py:103-111`.
- **Category:** tests (security)
- **What:** `signer.endswith("." + domain)` → `signer.endswith(domain)` survives the full self-check, before and after a600e7c. With it, `dkim=pass header.i=@evillinkedin.com` — a domain anyone can register and sign with — passes `signed_by(msg, "linkedin.com")`, and `xcommunity.n8n.io` passes for a forum: R02-001/R06-001 [P1] (forged letters reach every matching user's feed) reopened, silently. The checks cover a foreign signer, a failed signature, a non-Gmail top header, `linkedin.com.evil.example`, quoted and encoded payloads, but no prefix lookalike. Three more rules the module states are unguarded: a header whose quotes do not close is not believed (`A7`), a stray `)` outside a comment makes it unreadable (`A8`), a signer is held to `DOMAIN` (`A9`); these are second lines behind "read only Gmail's leading dkim run" (`A3`, guarded) and the raw-wire read (a600e7c, guarded), so they matter less.
- **Scenario:** a refactor of `signed_by` (to accept a list of suffixes, say) drops the dot; a stranger signs mail from `jobslinkedin.com` and sends a "job alert" with a phishing link to the team's mailbox; it is posted to users. The gate stays green.
- **Evidence:** `res/mutants.txt`: `A6_suffix_without_dot SURVIVED`, also `@1afd488`; `A7_unbalanced_ok`, `A8_stray_paren_ok`, `A9_domain_unchecked SURVIVED`; `A1`–`A4`, `W2` killed.
- **Fix:** add `header.i=@evillinkedin.com` and `header.d=xcommunity.n8n.io` to the refused lists, and one case each for an unclosed quote and a stray `)` in an otherwise valid header. Effort: S.
- **Confidence:** reproduced

### R15-003 [P2] Billing's late reads: money that moved on a late read would be told to nobody if broken, and the fairness the check claims is never observed
- **Where:** `src/tgparser/delivery/billing.py` `_check_late` (the `TROUBLE` branch), `_late` (`_late_seen` set before the read; the sort), `_check_payment` (`return str(exc) if row["invoice"] else None`); `tests/test_billing.py:185-240`.
- **Category:** tests (money)
- **What:** four rules of the late path survive their own breakage: (a) `_check_late`'s `elif status in TROUBLE: await _trouble(row, status, late=True)` replaced by `pass` — a late read finding `wrong_amount`, `refund_*` or `locked` would close nothing and tell no admin, which 0e85c7f (R01-002 [P1]) promises ("money that moved on it and bought nothing goes to the admins"); (b) `_late_seen[id] = at` moved after a successful read — an invoice whose late read raises stays first in line every pass, and ten of them hold every other expired invoice back until `GIVE_UP` (the code's own comment says the opposite); (c) the sort reversed — the check's message says "the longest unread first", but with 144 invoices at 10 a pass every one is read within one `LATE_POLL`, so the order is never seen; (d) 8c48135 (R01-005 follow-up) reverted — an invoice never made counts as a failed read, and raises a false «Heleket не отдаёт статус» after `UNREAD` — has no check.
- **Scenario:** (a) a payer's late `wrong_amount` (an exchange took its fee) sits as `expired`; nobody is told; the payer writes to support and the admins have no record of it.
- **Evidence:** `res/mutants.txt`: `B9_late_trouble_ignored`, `B4_late_seen_only_on_success`, `B3_late_newest_first`, `B14_unread_counts_never_made` `SURVIVED` (also `@1afd488`); `res/summary.txt`: `8c48135 … rc=0`. The rest of billing's new rules are guarded: `B1, B2, B5–B8, B10–B12, E1, E2` killed.
- **Fix:** in `test_billing.py`: a late read answering `wrong_amount` (closed `failed`, one alert); late reads that raise for 11 invoices while one other turns `paid` (it settles within a pass or two); more due than one `LATE_POLL` reads, checking the order; an invoice with no id whose read fails past `UNREAD` (no alert). Effort: S.
- **Confidence:** reproduced

### R15-004 [P3] The outbox's hold-aside: its core is guarded, its secondary rules are not
- **Where:** `src/tgparser/delivery/outbox.py` (`_land`, `_unwritten`, `_refused`, `_one`, `_ended`, `run`); `src/tgparser/__main__.py` (`until_stopped.stop`).
- **Category:** tests
- **What:** the property R03-001/R08-001 [P1] is about — a message Telegram took is never sent again while the database refuses to write it down, and a broadcast is reported once its last row is written — is guarded (`O4`, `O11`, `O14` killed). These survive: `O7` `_land` no longer writes the held rows down at a stop (a deploy just after a refusal cleared sends them again at the next start — the one duplicate path left); `O6` the admins are told once per held row instead of once (up to `2 × SEND_RATE` alerts in a burst); `O5` every refusal while the wait runs steps the backoff on; `O8` the backoff never starts over once a write goes; `O1` a refused write while a failed row is judged no longer pauses sending. Older rules on the same path are unguarded too: `O9` a group's flood wait would hold every DM's cards, `O10` no cap on requests in the air, and `S3` `until_stopped`'s cancel-once (e6e3951), which keeps uv's forwarded second SIGTERM from cutting the outbox's grace short.
- **Evidence:** `res/mutants.txt` (`O1, O5–O10, S3 SURVIVED`, also `@1afd488`).
- **Fix:** extend `test_outbox.py`'s refused-write check: stop the sender during the hold with the database back (a second sender sends nothing again); count the stuck alerts; read `refusals` after recovery; two SIGTERMs to `until_stopped` with a slow send in the air. Effort: S–M.
- **Confidence:** reproduced

### R15-005 [P3] 7ff82c2's check bites only when the gate runs as root, which neither gate does
- **Where:** `tests/test_ops.py:540` (`test_a_backup_made_as_root_is_the_deploying_user_s`), `scripts/backup.py:132`.
- **Category:** tests
- **What:** the fix (I2-004, R08-007) makes a backup made as root belong to the deploying user. The check's root case runs only `if os.geteuid() == 0`; as anyone else it asserts the files are the current user's, which the old code did too. CI runs as GitHub's `runner`, the VPS deploy as the deploying user: in both, the revert is green. It went red in this review only because the sandbox is root.
- **Evidence:** `bin/nonroot.py backup` on HEAD and on the 7ff82c2 revert: both `3 of 509 checks passed`. As root, the revert fails `AssertionError: …/home/tgparser-backups`.
- **Fix:** test the ownership step in-process with `os.geteuid` and `os.chown` patched (record the calls), whoever runs the gate. Effort: S.
- **Confidence:** reproduced

### R15-006 [P3] 2e7ce25's check reads the shell it runs in: in CI and in any clean shell it cannot fail, and `scripts/screens.py` has none
- **Where:** `tests/test_settings.py` (`test_the_self_check_runs_on_its_own_settings_not_the_shells`), `test_pipeline.py:24-31`, `scripts/screens.py`.
- **Category:** tests
- **What:** the check asserts that no setting `.env.example` names is in `os.environ`. That fails only when the gate is started from a shell carrying them — the incident itself — so reverting the runner's scrub leaves CI and every clean run green; and in name order the UX walk has already run by then. `scripts/screens.py`'s copy of the scrub has no check.
- **Evidence:** `res/summary.txt`: `2e7ce25 … rc=0`.
- **Fix:** run the runner's preamble (or `screens.py --help`-style) in a subprocess with `HELEKET_KEY`, `DRY_RUN`, `SOURCES` set, and assert they are gone. Effort: S.
- **Confidence:** reproduced

### R15-007 [P3] Smaller unguarded rules in the new code
- **Where / what:** `dedup.apart` — `pay is not None and row["pay"] is not None` dropped (`D4`): a repost that leaves out the budget becomes a second card, against apart's docstring; `heartbeat.Heartbeat.beat` — a `trouble()` that raises counted as well (`H4`): a database that cannot be read keeps the monitor green; mail `_journal` — the second read of a turned-away letter back on the event loop (`ML7`, 788254e); `llm._lets_through` — a vacancy named as a reason no longer lets through (`L7`): such an answer with no niche is not asked again; `telegram._unheard` never bounded (`U2`); `billing._late_seen` never pruned (`B13`).
- **Category:** tests
- **Evidence:** `res/mutants.txt` (`D4, H4, ML7, L7, U2, B13 SURVIVED`).
- **Fix:** one case each, in the area's module. Effort: S.
- **Confidence:** reproduced

### R15-008 [P3] The outbox checks' fake clock starts on 2027-01-15: after that day the gate slows every day, 28 s now, 100 s by September 2027, 184 s by mid-2028
- **Where:** `tests/helpers.py:651` (`FakeClock.__init__(at=1_800_000_000.0)`, also `LatencyClock`), `flush()`; `outbox.Sender._idle` (`IDLE = 30`).
- **Category:** tests (ops)
- **What:** 1 800 000 000 is 2027-01-15 08:00 UTC. Until then, a row queued at the real `time.time()` is already due on the fake clock. After it, every such row is in the fake clock's future, and `flush()` reaches it 30 fake seconds (`IDLE`) at a time, a query each: `test_each_new_order_reaches_exactly_the_users_it_matches` takes 0.01 s at 2026-12-21 and 24 s at 2027-03-28. Nothing goes red, but the deploy gate grows by about a third of a second a day, inside a deploy job that `deploy.yml` cuts at 15 minutes — on a small VPS that is a few years off, and a cut ssh leaves the deploy half done (R08-005's case).
- **Evidence:** `res/stab.txt`: `future_2027_01_14 28.5s`, `feb_end_* 42–43 s`, `eu_dst_*/us_dst_* 49–54 s` (March 2027), `future_2027_09_01 99.7s`, `future_2028_06_01 184.1s`, all `rc=0`; per-check times from `bin/clocktime.py`; a stack dump mid-check shows `flush → Sender.run → store.outbox_due`.
- **Fix:** start the fake clocks at `max(1_800_000_000, time.time() + DAY)` (or at the real time, rounded), so a row queued "now" is always due. Effort: S.
- **Confidence:** reproduced

### R15-009 [P3] One more check passes only by name order: the mailbox's counters check, since the cut-letter fix
- **Where:** `tests/test_mail.py:1176` (`test_mail_counts_its_cycles_strangers_and_replies`), against `test_mail_fetches_at_most_a_megabyte_of_a_letter` and `test_mail_cut_letter_is_counted_once_however_often_it_is_read` (f9be0b1, febb3a3).
- **Category:** tests
- **What:** the counters check asserts `vitals[1]` is the "последнее письмо" line. The cut-letter checks count today's `too_big`, which adds «⚠️ писем больше 1 МБ» above it; the counters check passes only because `test_mail_co…` sorts before `test_mail_cu…` and `test_mail_f…`. A rename turns the gate red for a reason unrelated to the change. Same kind as R10-008's three, which are still there (the reversed and shuffled runs fail on them).
- **Evidence:** `ORDER=reverse bin/shufrun.py test_mail_cut_letter_is_counted_once test_mail_counts_its_cycles` → `AssertionError: ['⚠️ неудачных циклов: 1', '⚠️ писем больше 1 МБ: 1, …`; `order_shuffle_2/3` fail there too.
- **Fix:** compare vitals by content rather than position, or count on a day of its own as 7bd5909 did. Effort: S.
- **Confidence:** reproduced

## Checked and found sound

- Each of the 41 commits whose revert went red on an assertion: the failing assertion names the fix's own behaviour (e.g. 1d9a914 "reported to whoever sent it", 20665a5 "the day's quota is spent", 9959b49/e7a24c2/8b3d0d1 "kept until an admin got it", 0e85c7f "paid after it expired: the plan all the same", b6217e2 "told once, while it lasts", 6b1811e the quoted-local-part forgery, a600e7c the encoded-word forgery).
- The 21 structural reds, re-broken by behaviour, are guarded: billing (`OPEN_MOST` off by one and never raised, `_ran_out`'s told/not-told rules, never-made closing, a paid invoice the store refuses, `UNREAD` both ways), `store.forget` (takes, URLs, open invoices, subscribers, the banned person's bare row, an ended group's chat, marks, the skipped count), mail `auth` (`A1`–`A4`), `dedup` (`D1–D3, D5–D8`), llm (`L1–L5, L8`), `notify.Owed` (`N1`–`N5`), the alert's whole-once log (`U1`), `account.Pace` (`P1`–`P4`), `/me`'s cache (`K1`, `K2`), the single-instance lock (`M1`, `M2`), the heartbeat (`H1–H3, H5, H6`), backups per SERVICE (`BK1`–`BK3`), the mail megabyte cap, body cap, off-loop parse, linear tag regex, LinkedIn signature first, cut-letter count (`ML1`–`ML6`), the stop order (`S1`, `S2`, `S4`), the Telegram reader's chat alerts, account-down and `/list` mark (`TA1`–`TA3`), e97d7ee's labels (`R1`).
- Equivalent survivors, not gaps: `F1` (the running-group refusal in `store.forget`: the handler refuses before it runs, with no await between), `L6` (`_verdict` rejects an unreadable `is_order` before `_lets_through` is asked), `A5` (first `@` instead of last: `DOMAIN` rejects what differs), `O2`/`O3`/`O13` (while a row is held the loop sleeps until the hold passes and writes down before it reads), `O12` (a group id has no `users` row), `W1`/`W3` (with the raw-wire read and `_WIRE`, an encoded word cannot carry a `;`, and `isspace` matches nothing `_SPACE` does not).
- No check is async or leaves a coroutine unawaited: the full run under `python -X dev` passes with no "never awaited" or "Task was destroyed"; the only warnings are unclosed files and connections in `test_dump.py`/`dump_all.py`.
- No new check swallows the failure it is about: the `except`/`suppress` sites in the new tests convert to a value that is then asserted, suppress the one exception the scenario raises on purpose, or clean up in a `finally`.
- Wall-clock budgets in checks have wide margins: the hostile letters take ≤ 30 ms against 1 s, `PAID` over 20 000 digits 40 ms against 0.5 s; real sleeps survive 3× CPU oversubscription.
- Time: 7bd5909's day of its own holds; no check reads the date in a way a midnight, month, year, February end, UTC midnight or DST change breaks.
- `deploy.sh` as it stands does what its comments say in six stubbed scenarios (R15-001's table).

## Questions for the owner

- Should the deploy harness (R15-001) be part of the gate itself, or a separate CI job (it needs bash and git, nothing else)?

## Noticed outside my scope

- `replay.db` is still tracked in git (R10-004): e93db9d moved the default scratch name off it but did not untrack it — R08.
- The deploy job's 15-minute cut (`deploy.yml timeout-minutes: 15`) ends the ssh session, which most likely hangs up `deploy.sh` wherever it is, rollback included (plausible, not tried); a `systemd-run` of the deploy on the box would outlive it — R08.
