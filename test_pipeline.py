"""Self-check: every check in tests/, in one process, in name order.

    uv run python test_pipeline.py           # all of it: CI and the deploy gate
    uv run python test_pipeline.py reddit    # only checks with "reddit" in their
                                             # name or their module's file name
    uv run python test_pipeline.py test_hn.py   # one module, whole

The checks are in tests/test_<area>.py, the fakes they share in tests/helpers.py.
This file is what they all rely on: the environment, set before anything of the
project is imported, and an in-memory database with every platform's tables.
They share that database, and some build on what an earlier check left in it:
a filtered run is a shortcut, the full run is the one that counts.
"""

import os

# A shell that sourced a real .env for scripts/llmprobe.py carries its keys,
# providers and chains: the checks are about the defaults, whatever it says.
for _key in [k for k in os.environ if k.startswith("MODEL_")
             or k.endswith(("_BASE_URL", "_API_KEY", "_TIMEOUT"))]:
    os.environ.pop(_key)
os.environ.update(
    TG_API_ID="1", TG_API_HASH="x", TG_SESSION="",
    BOT_TOKEN="123456:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw",
    ADMIN_IDS="7", LLM_API_KEY="x", DB_PATH=":memory:",
)
# Whatever the shell says, so the default is what gets checked.
os.environ.pop("SCORE_TIERS", None)
os.environ.pop("SCORE_MIN", None)
os.environ.pop("VACANCY_CHECK", None)
os.environ.pop("DROP_REASONS", None)

import importlib  # noqa: E402
import inspect  # noqa: E402
import pathlib  # noqa: E402
import sys  # noqa: E402

# Every project module a check touches is loaded here, before the bootstrap
# below changes a thing, so that a module reading a setting as it loads reads
# the default.
from src.tgparser.core import (  # noqa: E402, F401
    config,
    dedup,
    llm,
    logs,
    notify,
    pipeline,
    profile,
    registry,
    store,
)
from src.tgparser.core.config import cfg  # noqa: E402
from src.tgparser.core.models import Post  # noqa: E402, F401
from src.tgparser.delivery import telegram as bot  # noqa: E402, F401
from src.tgparser.sources.hn import adapter as hn  # noqa: E402, F401
from src.tgparser.sources.hn import api as hn_api  # noqa: E402, F401
from src.tgparser.sources.hn import store as hn_store  # noqa: E402
from src.tgparser.sources.hn import threads as hn_threads  # noqa: E402, F401
from src.tgparser.sources.mail import adapter as mail  # noqa: E402, F401
from src.tgparser.sources.mail import store as mail_store  # noqa: E402
from src.tgparser.sources.reddit import adapter as reddit  # noqa: E402
from src.tgparser.sources.reddit import rss  # noqa: E402, F401
from src.tgparser.sources.reddit import store as reddit_store  # noqa: E402
from src.tgparser.sources.telegram import adapter as reader  # noqa: E402, F401
from src.tgparser.sources.telegram import store as tg_store  # noqa: E402

store.connect()
tg_store.install()
mail_store.install()
reddit_store.install()
hn_store.install()
# The spacing between requests to Reddit is real time. The tests that are about
# it set their own; everywhere else it would only be minutes of sleeping.
reddit.REQUEST_GAP = 0.0
# Scoring is on out of the box, and every check that takes an order through the
# pipeline would otherwise call the real provider with a fake key. The checks
# that are about the score switch it back on; the default itself is checked
# on the class, which this does not touch.
cfg.score_tiers = frozenset()
# The vacancy check too, for the same reason; the checks about it switch it on.
cfg.vacancy_check = False

# The shared fakes, and the one patch they make, before any area's module.
import tests.helpers  # noqa: E402, F401

checks = {}
for path in sorted((pathlib.Path(__file__).parent / "tests").glob("test_*.py")):
    module = importlib.import_module(f"tests.{path.stem}")
    for name, fn in vars(module).items():
        if not name.startswith("test_"):
            continue
        # A name is a check's place in the run and its handle for a filter,
        # so no two checks may share one.
        if name in checks:
            sys.exit(f"{name} is in both {checks[name][0]} and {path.name}: rename one")
        # A check calls asyncio.run itself; called here, a coroutine would be
        # created, never awaited, and reported as passed.
        if inspect.iscoroutinefunction(fn):
            sys.exit(f"{name} in {path.name} is async: make it a plain function")
        checks[name] = (path.name, fn)

wanted = sys.argv[1:]
chosen = [(name, fn) for name, (file, fn) in sorted(checks.items())
          if not wanted or any(part in name or part in file for part in wanted)]
if not chosen:
    sys.exit(f"no check matches {' '.join(wanted)}")
for name, fn in chosen:
    fn()
    print(f"ok  {name}")
print(f"\n{len(chosen)} of {len(checks)} checks passed" if wanted else "\nall checks passed")
