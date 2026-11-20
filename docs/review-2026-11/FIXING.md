# Fixer brief (phase 3)

You fix one group of findings from the pre-launch review, in your own git
worktree. The findings are in `docs/review-2026-11/findings/` (read the full
entries you are given, including their evidence and repro paths). The
orchestrator merges your commits into `claude/nifty-bell-sc7dv4`; you never
push, and nothing goes near `main` (a push to `main` deploys production).

## For each finding, in order

1. **Read** `CLAUDE.md`, the `CLAUDE.md` of the layer, the doc of the area
   (CLAUDE.md's table) and the decisions in `docs/product/decisions.md` that
   touch it. Don't undo a documented decision; if the fix needs one changed,
   say so in your report and do the smallest safe thing.
2. **Reproduce first.** Write the check that fails today, in the
   `tests/test_<area>.py` module for its area, using the fakes in
   `tests/helpers.py`. Run it filtered (`uv run python test_pipeline.py
   <name-part>`) and see it fail for the reason the finding gives. If it does
   not fail — the finding is wrong or already handled — don't fix anything for
   it: record "not reproduced" and why, and go on.
3. **Fix** with the smallest change that makes the check pass, in the style of
   the code around it. Comments explain why, in full sentences. Dependencies
   point inwards (`core/` imports no platform). No new dependency.
4. **Docs:** a change in behaviour updates the area's doc in the same commit;
   a new setting goes into `.env.example` with a comment. Anything a user
   reads is written in `delivery/texts.py` and `delivery/texts_en.py` both;
   no long dash anywhere the bot speaks.
5. **Full self-check** `uv run python test_pipeline.py` — green before every
   commit. (The first `uv run` in a fresh worktree creates its `.venv`.)
6. **Commit** one finding (or one tight cluster) per commit, by the repo's
   convention: `fix(scope): <what changed for the team>`, a body that names
   the finding IDs and says why, and these two trailer lines at the end:

       Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
       Claude-Session: https://claude.ai/code/session_01XSjcufv4eLAAZCtJ8Sx1eg

## Rules

- Stay inside your group's files. If you must touch a shared file
  (`tests/helpers.py`, `texts.py`, `docs/bot.md`, `docs/operations.md`), keep
  the change small and name it in the report — others are editing in parallel.
- Never touch production, a real `.env`, real tokens; nothing is sent anywhere.
- Don't rewrite unrelated code, don't reformat, don't rename.
- If a fix turns out to need an owner's decision (prices, legal text, product
  behaviour beyond the finding), stop at a proposal in your report.

## Report (your final message, ≤ 300 words)

- Your worktree's branch name (`git rev-parse --abbrev-ref HEAD`) and the
  commits (`git log --oneline <base>..HEAD`).
- Per finding: fixed (commit) | not reproduced (why) | left for the owner (why).
- Shared files you touched, and the self-check result.
