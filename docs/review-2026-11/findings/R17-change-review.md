# R17 — the branch reviewed as one pull request

Scope covered: `git diff f15ce2c..HEAD` of `src/`, `scripts/`, `deploy/`,
`.github/`, `tests/helpers.py`, `test_pipeline.py`, `pyproject.toml`,
`uv.lock` (packages only), `.env.example`, `.gitignore`, read hunk by hunk and,
for the changed functions, whole in context: `core/notify.py`, `core/llm.py`
(`_word`, `_flag`, `_reason`, `_section`, `parse`, `_json_call`),
`core/dedup.py`, `core/pipeline.py`, `core/niches.clean`, `core/config.py`,
`core/store.py` (`_parsed`, payments, `_hears`, `forget`/`footprint`,
`record_delivery`, `order_by_hash`), `delivery/telegram.py` (`alert`,
`_alert_to`, `_unheard`, `_owed`/`_tell`/`_tell_later`, `_lost`, `_stuck`,
`_nobody_subscribed`, `_send_row`, `outbox_loop`, `_settled`, `cb_pitch`,
`/forget`, `cmd_user`), `delivery/outbox.py` (whole `Sender`),
`delivery/heartbeat.py`, `delivery/billing.py` (whole), `delivery/account.py`
(`Pace`, `_kept_from`), `__main__.py`, `sources/telegram/` (adapter and
store), `sources/mail/adapter.py`, `sources/reddit|hn|boards` alert paths,
`scripts/deploy.sh`, the units, CI. History: `git log f15ce2c..HEAD` (145
commits: 78 fixes, 50 `docs(review)`, 19 merges), every commit's subject,
trailers, finding IDs and whether it carried a doc. I1 and I2 were skimmed
first and are not repeated; the third wave (W3-A..F, after I1/I2's base
8f71055) got the closest reading. Self-check green at HEAD (run here).
Repros in
`/tmp/claude-0/-home-user-tg-parser/07046903-e027-55b9-ab42-9bbcb2d5205c/scratchpad/r17/`
(`boot.py` sets up the self-check's environment).

Not covered: the money path as scenarios (R14), security of the added code
(R13), mutation strength of the new checks (R15), docs and texts drift beyond
what a commit left behind (R16); `tests/test_*.py` beyond the helpers and the
parts a finding needed; `scripts/backup.py` and `test_ops.py` beyond a skim
(I2 ran them).

## Findings

(being written)

## Checked and found sound

## Questions for the owner

## Noticed outside my scope
