"""scripts/eval.py and the labelled set it measures the gates on.

Run through test_pipeline.py at the repo root. No provider is asked: these
checks only load the set the way a run would, and read answers the way a run
does, so a set that no longer loads is found here rather than by the first run
after a prompt edit.
"""

import contextlib
import importlib.util
import os
import pathlib
import sys

from src.tgparser.core import llm

ROOT = pathlib.Path(__file__).parent.parent
HARD = ROOT / "evals" / "hard_cases.jsonl"


@contextlib.contextmanager
def _eval_module():
    """scripts/eval.py as a module, its import side effects undone: it sets
    DRY_RUN and DB_PATH for itself, and imports capture from its own folder."""
    saved_env = {k: os.environ.get(k) for k in ("DRY_RUN", "DB_PATH")}
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        spec = importlib.util.spec_from_file_location("eval_script", ROOT / "scripts" / "eval.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.path.remove(str(ROOT / "scripts"))
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_the_eval_set_loads_as_a_run_would():
    """Every row of the hard cases carries a label the run knows, every
    `accept` is a reason stage 2 can give, and the posts build."""
    with _eval_module() as ev:
        rows = ev.capture.read(HARD)
        posts = ev.capture.posts(rows)
        measured = ev._labelled(rows)
    assert len(measured) == len(rows) == len(posts), "every row of the seed is labelled"
    labels = {row["label"] for row in rows}
    assert {"order", "vacancy", "not_order"} <= labels, labels
    assert labels - {"order", "vacancy", "not_order"} <= set(llm.REJECT_REASONS), labels
    for row in rows:
        assert set(row.get("accept", ())) <= set(llm.REJECT_REASONS), row
    assert "not_dev" not in labels, "the old name of not_niche"


def test_the_eval_expects_what_the_bot_does():
    """An order and a vacancy are wanted, as cards of their own kind; a reason
    and a doubtful card are no delivery."""
    with _eval_module() as ev:
        assert ev._wanted("order") and ev._wanted("vacancy")
        assert not any(ev._wanted(reason) for reason in (*llm.REJECT_REASONS, "not_order"))

        def delivered(tier, label, outcome="order"):
            result = {"stage1": {"passed": True},
                      "stage2": {"outcome": outcome, "tier": tier}}
            return ev._delivered(result, label)

        assert delivered("a", "order") and delivered("v", "vacancy")
        assert not delivered("v", "order"), "an order read as a vacancy reaches the wrong readers"
        assert not delivered("a", "vacancy"), "and the other way round"
        assert not delivered("b", "order"), "a doubtful card is sent to nobody"
        assert not delivered(None, "no_pay", outcome="rejected")
        assert delivered("a", "no_pay"), "a reason let through is a card that should not be"
