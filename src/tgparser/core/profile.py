"""Who we are and what we have built: the half of the scoring prompt that is ours.

The portfolio is also the one source of projects a drafted reply may mention.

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
    path = Path(cfg.profile_dir) / name
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError) as exc:
        # Read on every scored order, so this must not raise: an unreadable
        # file is scored against as an empty one, and said so.
        log.warning("cannot read %s: %s", path, exc)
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
    """Fail fast when scoring or the vacancy check is on and there is nothing
    to judge against.

    Both are on by default, so this runs on every start — and deploy.sh runs
    the self-check, which calls it against the repo's own profile, before it
    restarts anything: a team.md that would stop the bot stops the deploy
    first, with the old process still running."""
    if not (cfg.score_tiers or cfg.vacancy_check):
        return
    where = Path(cfg.profile_dir).resolve()
    if not team():
        raise SystemExit(
            f"orders and vacancies are judged against {where / TEAM}, and it is missing,"
            " empty or unreadable. Fill it in, or set SCORE_TIERS= (empty) and"
            " VACANCY_CHECK=0 to turn both off"
        )
    if not cases():
        log.warning("%s has no '## ' cases: orders are scored against %s alone",
                    where / PORTFOLIO, TEAM)
    if (size := len(team()) + len(portfolio())) > SIZE_WARN:
        log.warning("profile is %d characters, over %d: every scored order pays for all of it",
                    size, SIZE_WARN)
