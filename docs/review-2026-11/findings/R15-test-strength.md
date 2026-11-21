# R15 — Test strength: do the new checks guard the fixes, and is the gate stable?

Scope covered: every fix commit in `f15ce2c..44f4605` (78, `docs(review)`
excluded). The 72 with a non-test diff under `src/`, `scripts/`, `deploy/` or
`test_pipeline.py` were each reverted (`git show <sha> -- … | patch -R`) in a
fresh `git archive` extract and the full self-check run. Where a revert went
red only on a missing name (`AttributeError`, `NameError`, `ImportError`, a
changed signature) or `patch` rejected hunks, the behaviour was re-broken by
hand with the smallest edit that keeps the names: 106 such mutants, plus
mutants of the riskiest new code (outbox hold-aside, billing late reads /
`OPEN_MOST` / `_ran_out`, `store.forget`, mail `auth.py`, `dedup.apart`, llm
`_reason`/`_flag`, `notify.Owed`, the alert's `_unheard`, the heartbeat,
`account.Pace`, `/me`'s `_kept`, `__main__`'s stop and lock, backups,
`deploy.sh`). `scripts/deploy.sh` was also run against stubs. Gate
stability: repeat runs, a moved clock (midnight Moscow at every point of the
run, month, year and February ends, UTC midnight, EU and US DST), hash seeds,
check order, dev mode, CPU starvation. Not covered: 6483f37 (dependency
bumps: reverting needs another venv; nothing in `tests/` pins a version),
66eed85 (docs only).

Method, so it can be re-run — scratch scripts in
`/tmp/claude-0/-home-user-tg-parser/07046903-e027-55b9-ab42-9bbcb2d5205c/scratchpad/r15/`:
`bin/mut.sh <sha>` reverts one commit's non-test diff and runs the gate
(`res/summary.txt`, a log per commit); `bin/mutants.py spec{1,2,3}.py`
applies string mutants (`res/mutants.txt`); `bin/clockrun.py` runs the gate
with the wall clock moved (`FAKE_AT=<ISO moment>`: `time.time/time_ns/
localtime/gmtime/strftime/ctime` and `datetime.now/utcnow/today`,
`date.today` moved and still flowing, monotonic not — there is no `faketime`
on the box); `bin/shufrun.py` reorders the checks (`ORDER=reverse|shuffle:N|
modules:N`); `bin/stab.py plan_*.py` runs a plan of those (`res/stab.txt`);
`bin/nonroot.py` runs the gate with `os.geteuid()` answering 1000;
`deploy/run.sh <scenario> [deploy.sh]` runs a `deploy.sh` in a throwaway
clone against stubs of `uv`, `sudo`, `systemctl`, `install`, `sleep` and
`journalctl`, with a local remote one commit ahead.

## Summary of the mutation run

| | commits / mutants |
|---|---|
| Reverted, gate red on an assertion about the fix | 41 commits |
| Reverted, red only on a missing name or a rejected hunk → re-broken by hand | 21 commits, every one red on its behaviour except as listed below |
| Reverted, gate green: no check exists | 8c48135, 303b785, efe03fd, 8d86664, a70ee32, da86f2b (R15-001, R15-003) |
| Reverted, green in a clean shell only | 2e7ce25 (R15-006) |
| Reverted, red only when the gate runs as root | 7ff82c2 (R15-005) |
| Green but nothing to guard | 76b8798, 1e665d4 (comments only), e97d7ee (the hunk did not apply; re-broken by hand: red) |
| Own mutants | 106: 75 killed, 31 survived; 9 of the survivors judged equivalent (below) |

## Findings

### R15-001 [P2] The deploy's own fixes have no check: rollback, the 20-second watch, `--frozen`, the start backoff can all be undone with the gate green
- **Where:** `scripts/deploy.sh` (`stays_up`, `roll_back`, the `uv sync` and self-check branches), `deploy/tgparser.service.in`, `.github/workflows/test.yml`; `tests/test_ops.py` reads `deploy.sh` only for its placeholders (`test_the_deploy_renders_every_unit_it_installs`).
- **Category:** tests
- **What:** five fix commits change only the deploy path and add no check: 303b785 (R08-003 [P1], the watch that catches a bot dying at 4–6 s), efe03fd and 8d86664 (R08-005, rolling back a failed deploy, also after `uv sync` fails), a70ee32 (R08-008, `--frozen --no-sync` in the unit, the deploy and CI), da86f2b (R08-010, the start backoff). Each reverted alone leaves the full self-check green, and so do `roll_back() { return; …`, `stays_up() { return 0; …` and dropping the rollback after a failed `uv sync`. 303b785's message says it was "checked against stubs of systemctl/uv/git", but the stubs were not committed. The deploy is the gate's own enforcement: a regression here is found only by a bad deploy to production.
- **Scenario:** someone simplifies `deploy.sh` (or merges two branches that both touched it) and drops the MainPID/NRestarts comparison or the `roll_back` call; CI and the VPS self-check stay green; the next bad `.env` deploys green into a crash loop again (R08-003), or a red self-check leaves the rejected commit on disk for the next restart (R08-005).
- **Evidence:** `res/summary.txt` rows for the five commits (`rc=0`); `res/mutants.txt` `X1_rollback_noop`, `X2_stays_up_always`, `X3_no_rollback_after_sync_fail`: `SURVIVED`. The stub harness shows a check is cheap and discriminating (2 s per scenario, no root, no network):
  ```
  deploy/run.sh <s>             HEAD's deploy.sh                    f15ce2c's deploy.sh
  healthy                       rc=0 head=B, 1 restart              rc=0 head=B
  selfcheck_red                 rc=1 head=A, restarted on A         rc=1 head=B  (rejected commit left on disk)
  sync_red                      rc=1 head=A, restarted on A         rc=1 head=B
  crash (dies within the watch) rc=1 head=A, back up on A           rc=0 head=B  (green into a crash loop)
  crash_both                    rc=1 head=A, "did not stay up" ×2
  selfcheck_red_stopped         rc=1 head=A, 0 restarts (a stopped bot stays stopped)
  ```
  HEAD's `deploy.sh` does what its comments say in all six.
- **Fix:** commit the stub harness as a check in `tests/test_ops.py` (bash and git are on CI and the VPS): the six scenarios above, asserting exit code, HEAD, restarts and that the tree is clean; plus a static check that the unit and the deploy run `--frozen --no-sync` and the unit carries the restart backoff keys. Effort: M.
- **Confidence:** reproduced

### R15-002 [P2] A one-character regression in the DKIM trust check would let any domain ending in `linkedin.com` (or a forum's domain) vouch for a letter, and no check would notice
- **Where:** `src/tgparser/sources/mail/auth.py:120` (`signed_by`); the cases in `tests/test_linkedin.py:371-386, 434-439` and `tests/test_mail.py:103-111`.
- **Category:** tests (security)
- **What:** `signer.endswith("." + domain)` → `signer.endswith(domain)` survives the full self-check. With it, `dkim=pass header.i=@evillinkedin.com` — a domain anyone can register and sign with — passes `signed_by(msg, "linkedin.com")`, and `xcommunity.n8n.io` passes for a forum. That reopens R02-001/R06-001 [P1] (forged letters reach every matching user's feed) silently. The checks cover a foreign signer, a failed signature, a non-Gmail top header and `linkedin.com.evil.example`, but no prefix lookalike. Three more rules the module's docstring states are unguarded too: a header whose quotes do not close is not believed (`A7`), a stray `)` outside a comment makes it unreadable (`A8`), and a signer is held to `DOMAIN` (`A9`); these are second lines behind the "read only Gmail's leading dkim run" rule, which is guarded (`A3` killed), so they matter less.
- **Scenario:** a refactor of `signed_by` (say, to accept a list of suffixes) drops the dot; a stranger signs mail from `jobslinkedin.com`, sends a "job alert" with a phishing link to the team's mailbox; it is posted to users. The gate stays green.
- **Evidence:** `res/mutants.txt`: `A6_suffix_without_dot SURVIVED`; `A7_unbalanced_ok`, `A8_stray_paren_ok`, `A9_domain_unchecked SURVIVED`; `A1`–`A4` killed. (`A5`, the first `@` instead of the last, survives but is equivalent while `DOMAIN` holds.)
- **Fix:** add `header.i=@evillinkedin.com`, `header.d=xcommunity.n8n.io` to the refused lists, and one case each for an unclosed quote and a stray `)` in an otherwise valid header. Effort: S.
- **Confidence:** reproduced

### R15-003 [P2] Billing's late reads: "money moved and bought nothing" on a late read is told to nobody if broken, and the fairness the check claims is never observed
- **Where:** `src/tgparser/delivery/billing.py` `_check_late` (the `TROUBLE` branch), `_late` (`_late_seen` set before the read; sort key), `_check_payment` (`return str(exc) if row["invoice"] else None`); `tests/test_billing.py:185-240`.
- **Category:** tests (money)
- **What:** four rules of the late path survive their own breakage: (a) `_check_late`'s `elif status in TROUBLE: await _trouble(row, status, late=True)` replaced by `pass` — a late read finding `wrong_amount`, `refund_*` or `locked` would close nothing and tell no admin, which 0e85c7f (R01-002 [P1]) promises ("money that moved on it and bought nothing goes to the admins"); (b) `_late_seen[id] = at` moved after a successful read — an invoice whose late read raises stays first in line every pass, and ten of them hold every other expired invoice back until `GIVE_UP` (the code's comment says the opposite); (c) the sort reversed — the check's assertion message says "the longest unread first", but with 144 invoices and 10 a pass every one is read within one `LATE_POLL`, so the order is never seen; (d) 8c48135 (R01-005 follow-up) reverted — an invoice never made counts as a failed read and raises a false "Heleket не отдаёт статус" after `UNREAD` — has no check at all.
- **Scenario:** (a) a payer's late `wrong_amount` (exchange took its fee) sits as `expired`; nobody looks; the payer writes to support with no record on the admins' side.
- **Evidence:** `res/mutants.txt`: `B9_late_trouble_ignored`, `B4_late_seen_only_on_success`, `B3_late_newest_first`, `B14_unread_counts_never_made` `SURVIVED`; `res/summary.txt`: `8c48135 … rc=0`. The rest of billing's new rules are guarded: `B1, B2, B5–B8, B10–B12, E1, E2` killed.
- **Fix:** in `test_billing.py`, a late read answering `wrong_amount` (closed `failed`, one alert); a late read that raises for 11 invoices while one other is `paid` (the paid one settles within a pass or two); more due than one `LATE_POLL` reads, checking the order; an invoice with no id whose read fails for `UNREAD` (no alert). Effort: S.
- **Confidence:** reproduced

### R15-004 [P3] The outbox's hold-aside: its core is guarded, its secondary rules are not
- **Where:** `src/tgparser/delivery/outbox.py` (`_land`, `_unwritten`, `_refused`, `_one`, `_ended`, `run`).
- **Category:** tests
- **What:** the property R03-001/R08-001 [P1] is about — a message Telegram took is never sent again while the database refuses to write it down, and a broadcast is reported once its last row is written — is guarded (`O4`, `O14`, `O11` killed). These survive: `O7` `_land` no longer writes the held rows down at a stop (a deploy during a refusal that has just cleared sends them all again at the next start — the one duplicate path left); `O6` the admins are told once per held row instead of once (up to `2 × SEND_RATE` alerts in one burst); `O5` every refusal while the wait runs steps the backoff on; `O8` the backoff never starts over once a write goes; `O1` a refused write while a failed row is judged no longer pauses sending. Two older rules on the same path are unguarded as well: `O9` a group's flood wait holds every DM's cards, `O10` no cap on requests in the air; and `__main__.until_stopped`'s once-only cancel (`S3`, e6e3951), which keeps uv's forwarded second SIGTERM from cutting the outbox's grace short.
- **Evidence:** `res/mutants.txt` (`O1, O5–O10`, `S3` `SURVIVED`). `O2`, `O3` (unwritten rows not excluded from a page read), `O12`, `O13` survive but are equivalent: while any row is held the loop sleeps until the hold passes and writes down before it reads, and a group id has no `users` row to flag.
- **Fix:** extend `test_outbox.py`'s refused-write check: stop the sender during the hold with the database back (nothing sent again by a second sender); count the stuck alerts; read `refusals` after recovery; two SIGTERMs to `until_stopped` with a slow send in the air. Effort: S–M.
- **Confidence:** reproduced

### R15-005 [P3] 7ff82c2's check bites only when the gate runs as root, which neither gate does
- **Where:** `tests/test_ops.py:540` (`test_a_backup_made_as_root_is_the_deploying_user_s`), `scripts/backup.py:132`.
- **Category:** tests
- **What:** the fix (I2-004, R08-007) makes a backup made as root belong to the deploying user. The check's root case runs only `if os.geteuid() == 0`; as anyone else it asserts the files are the current user's, which the old code also did. CI runs as GitHub's `runner`, the VPS deploy as the deploying user: in both, the revert is green. It went red here only because this sandbox is root.
- **Evidence:** `bin/nonroot.py backup` on HEAD and on the 7ff82c2 revert: both `3 of 509 checks passed`. As root: the revert fails `AssertionError: …/home/tgparser-backups`.
- **Fix:** test the ownership step in-process with `os.geteuid` and `os.chown` patched (record the calls), whoever runs the gate. Effort: S.
- **Confidence:** reproduced

### R15-006 [P3] 2e7ce25's check reads the shell it runs in: in CI and in any clean shell it cannot fail, and `scripts/screens.py` has none
- **Where:** `tests/test_settings.py` (`test_the_self_check_runs_on_its_own_settings_not_the_shells`), `test_pipeline.py:24-31`, `scripts/screens.py:24-30`.
- **Category:** tests
- **What:** the check asserts that no setting `.env.example` names is in `os.environ`. That fails only when the gate is started from a shell carrying them — the incident itself — so reverting the runner's scrub leaves CI and every clean run green; and by the time it runs (name order) the UX walk has run. `scripts/screens.py`'s copy of the scrub has no check.
- **Evidence:** `res/summary.txt`: `2e7ce25 … rc=0`.
- **Fix:** run `test_pipeline.py --collect-only`-style (or a tiny subprocess of the runner's preamble) with `HELEKET_KEY`, `DRY_RUN`, `SOURCES` set in its environment and assert they are gone; the same for `screens.py`. Effort: S.
- **Confidence:** reproduced

### R15-007 [P3] Smaller unguarded rules in the new code
- **Where / what:** `dedup.apart` — `pay is not None and row["pay"] is not None` dropped (`D4`): a repost that leaves out the budget becomes a second card, against apart's docstring; `heartbeat.Heartbeat.beat` — a `trouble()` that raises counted as well (`H4`): a database that cannot be read keeps the monitor green; `llm._lets_through` — a vacancy named as a reason no longer lets through (`L7`): such an answer with no niche is not asked again; `telegram._unheard` never bounded (`U2`); `billing._late_seen` never pruned (`B13`).
- **Category:** tests
- **Evidence:** `res/mutants.txt` (`D4, H4, L7, U2, B13 SURVIVED`).
- **Fix:** one case each, in the area's module. Effort: S.
- **Confidence:** reproduced

## Checked and found sound

- Each of the 41 commits whose revert went red on an assertion: the failing assertion names the fix's own behaviour (e.g. 1d9a914 "reported to whoever sent it", 20665a5 "the day's quota is spent", 9959b49/e7a24c2/8b3d0d1 "kept until an admin got it", 0e85c7f "paid after it expired: the plan all the same", b6217e2 "told once, while it lasts", 6b1811e the quoted-local-part forgery).
- The 21 structural reds, re-broken by behaviour: billing (`OPEN_MOST` off by one and never raised, `_ran_out` told/not told rules, never-made closing, a paid invoice the store refuses, `UNREAD` both ways), `store.forget` (takes, URLs, open invoices, subscribers, the banned person's bare row, an ended group's chat, marks, the skipped count — `F1`, the running-group refusal, is equivalent: the handler refuses before `store.forget` runs), mail `auth` (`A1`–`A4`), `dedup` (`D1–D3, D5–D8`), llm (`L1–L5, L8`; `L6` equivalent: `_verdict` rejects an unreadable `is_order` before `_lets_through` is asked), `notify.Owed` (`N1`–`N5`), the alert's whole-once log (`U1`), `account.Pace` (`P1`–`P4`), `/me`'s cache (`K1`, `K2`), the single-instance lock (`M1`, `M2`), the heartbeat (`H1–H3, H5, H6`), backups per SERVICE (`BK1`–`BK3`), the mail megabyte cap, body cap, off-loop parse, linear tag regex, LinkedIn signature first (`ML1`–`ML7`), the stop order (`S1`, `S2`, `S4`), the Telegram reader's chat alerts and account-down (`TA1`–`TA3`), the REJECT_LABELS of e97d7ee (`R1`).
- No check is async or leaves a coroutine unawaited: the full run under `python -X dev` (asyncio debug, all warnings) passes with no "never awaited" or "Task was destroyed" line; the only warnings are unclosed files and connections in `test_dump.py`/`dump_all.py`.
- No new check swallows every exception: the four `except Exception`/`suppress` sites in the new tests either convert to a value that is then asserted or suppress the one exception the scenario raises on purpose.
- Wall-clock budgets in checks have wide margins: the hostile letters of `test_mail_reads_a_hostile_letter_in_linear_time` take ≤ 30 ms against 1 s, `PAID` over 20 000 digits 40 ms against 0.5 s.
- `deploy.sh` as it stands does what its comments say in six stubbed scenarios (R15-001's table).

## Questions for the owner

- Should the deploy harness (R15-001) be part of the gate, or a separate CI job (it needs bash and git, nothing else)?

## Noticed outside my scope

- `replay.db` is still tracked in git (R10-004; e93db9d stopped writing to it but did not untrack it) — R08/R12.
