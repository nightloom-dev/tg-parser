"""Who we are and what we have built: the half of the scoring prompt that is ours.

Two markdown files under PROFILE_DIR, kept in the repo so that a change of
positioning is a reviewed commit that deploys itself:

  team.md       directions, stack, what we do not take, money and format
  portfolio.md  past projects, one per "## " heading

HTML comments are notes for whoever edits the files and never reach the model.
Read on every call rather than once: two small files, a few orders an hour.
"""

import logging
import re
from pathlib import Path

from .config import cfg

log = logging.getLogger(__name__)

TEAM, PORTFOLIO = "team.md", "portfolio.md"
# Past this the profile is most of every scoring request, and it is billed once
# per order. One to three lines per case keeps a long portfolio well under it.
SIZE_WARN = 12_000

_COMMENT = re.compile(r"<!--.*?-->", re.S)
_CASE = re.compile(r"^##[ \t]+(.+?)[ \t]*$", re.M)


def _read(name: str) -> str:
    try:
        raw = (Path(cfg.profile_dir) / name).read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    return _COMMENT.sub("", raw).strip()


def team() -> str:
    return _read(TEAM)


def portfolio() -> str:
    return _read(PORTFOLIO)


def cases() -> frozenset[str]:
    """The "## " titles in portfolio.md: the only case names a score may cite."""
    return frozenset(_CASE.findall(portfolio()))


def validate() -> None:
    """Fail fast when scoring is on and there is nothing to score against."""
    if not cfg.score_tiers:
        return
    where = Path(cfg.profile_dir).resolve()
    if not team():
        raise SystemExit(f"SCORE_TIERS is set, but {where / TEAM} is missing or empty")
    if not cases():
        log.warning("%s has no '## ' cases: orders are scored against %s alone",
                    where / PORTFOLIO, TEAM)
    if (size := len(team()) + len(portfolio())) > SIZE_WARN:
        log.warning("profile is %d characters, over %d: every scored order pays for all of it",
                    size, SIZE_WARN)
