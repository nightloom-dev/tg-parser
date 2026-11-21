"""Settings: what the start reads, and what it no longer does.

Run through test_pipeline.py at the repo root.
"""

import importlib.util
import logging
import os
import pathlib
import re

from src.tgparser.core import config


class _Kept(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def test_a_setting_of_a_removed_feature_starts_with_a_warning_not_a_stop():
    """The score, the vacancy check, the drafted reply and the team's profile
    are gone, and an .env written for them still names their settings. Values
    that used to stop the start — a SCORE_MIN of "five", a REPLY_TIERS of
    "true" — now do nothing, and the start says which lines to take out."""
    for name in ("SCORE_TIERS", "SCORE_MIN", "SCORE_TIMEOUT", "MODEL_SCORE", "VACANCY_CHECK",
                 "REPLY_TIERS", "REPLY_TIMEOUT", "REPLY_MAX_CHARS", "MODEL_REPLY",
                 "PROFILE_DIR", "LLM_HEDGE_AFTER", "DROP_REASONS"):
        assert name in config.REMOVED, name
    old = {"SCORE_TIERS": "true", "SCORE_MIN": "five", "VACANCY_CHECK": "maybe",
           "REPLY_TIERS": "true", "MODEL_SCORE": "", "MODEL_REPLY": "nowhere:model",
           "PROFILE_DIR": "/nowhere", "LLM_HEDGE_AFTER": "soon",
           "DROP_REASONS": "not_dev ad self_promo digest no_task"}
    saved = {name: os.environ.get(name) for name in config.REMOVED}
    kept, level = _Kept(), config.log.level
    config.log.addHandler(kept)
    config.log.setLevel(logging.WARNING)
    try:
        for name in config.REMOVED:
            os.environ.pop(name, None)
        config.validate()
        assert kept.lines == [], "a clean .env starts without a word"
        os.environ.update(old)
        config.validate()
        assert len(kept.lines) == 1, kept.lines
        assert all(name in kept.lines[0] for name in old), kept.lines[0]
        assert config.removed() == [name for name in config.REMOVED if name in old]
    finally:
        config.log.removeHandler(kept)
        config.log.setLevel(level)
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    assert [var for var, _ in config.chains()] == ["MODEL_CHEAP", "MODEL_SMART"], \
        "the two stages are the only models there are"


def test_the_service_needs_no_profile_directory():
    """The team's profile was read at the start; nothing reads one now."""
    root = pathlib.Path(__file__).parent.parent
    assert not (root / "profile").exists(), "nothing in the checkout to read"
    assert importlib.util.find_spec("src.tgparser.core.profile") is None
    for path in (root / "src").rglob("*.py"):
        assert "profile import" not in path.read_text() and "import profile" not in \
            path.read_text(), f"{path} still reads the profile"


def test_the_self_check_runs_on_its_own_settings_not_the_shells():
    """A deploy by hand runs from a shell that may have sourced the production
    .env, and test_pipeline.py drops what it carries before anything is
    imported: Heleket's keys would have the walk open a real invoice, and
    DRY_RUN or SOURCES would change what the checks see. Every setting
    .env.example names is one the runner sets itself, or not set at all."""
    own = {"TG_API_ID", "TG_API_HASH", "TG_SESSION", "BOT_TOKEN", "ADMIN_IDS", "LLM_API_KEY",
           "DB_PATH"}
    example = (pathlib.Path(__file__).parent.parent / ".env.example").read_text()
    named = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]*)=", example, re.M))
    assert {"HELEKET_MERCHANT", "HELEKET_KEY", "MAIL_PASS", "DRY_RUN", "SOURCES",
            "WEB3CAREER_TOKEN", "MODEL_CHEAP"} <= named, "the example names every setting"
    carried = sorted(name for name in named - own if name in os.environ)
    assert not carried, f"the shell's {carried} reached the checks"
