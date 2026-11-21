# R15 — Test strength: do the new checks guard the fixes, and is the gate stable?

Scope covered: every fix commit in `f15ce2c..44f4605` (78, `docs(review)`
excluded) — the 72 with a non-test diff under `src/`, `scripts/`, `deploy/`
or `test_pipeline.py` reverted in a fresh `git archive` extract and the full
self-check run on each; behaviour-level mutants of my own (106) where a revert
went red only on a missing name, or the code is the riskiest new code (outbox
hold-aside, billing late reads / `OPEN_MOST` / `_ran_out`, `store.forget`,
mail `auth.py`, `dedup.apart`, llm `_reason`/`_flag`, `notify.Owed`, the
heartbeat, the pace, `__main__`'s stop and lock, backups, `deploy.sh`);
`deploy.sh` run against stubs; gate stability (repeat runs, moved clock,
hash seeds, check order). Not covered: in progress — see the end.

Method, so it can be re-run: scratch scripts in
`/tmp/claude-0/-home-user-tg-parser/07046903-e027-55b9-ab42-9bbcb2d5205c/scratchpad/r15/`
(`bin/mut.sh <sha>` reverts one commit's non-test diff and runs the gate;
`bin/mutants.py spec*.py` applies string mutants; `bin/clockrun.py` runs the
gate with the wall clock moved (`FAKE_AT=`, `time.*` and `datetime.*` moved,
monotonic not — no `faketime` on the box); `bin/shufrun.py` reorders the
checks; `deploy/run.sh <scenario>` runs `scripts/deploy.sh` against stubs of
`uv`, `sudo`, `systemctl`, `install`, `sleep`, `journalctl` and a local git
remote). Results: `res/summary.txt` (reverts), `res/mutants.txt`,
`res/stab.txt`.

## Findings

(being written — see the summary table at the end of the file while it is)

## Checked and found sound

## Questions for the owner

## Noticed outside my scope
