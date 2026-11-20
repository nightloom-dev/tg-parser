"""Operations: the start as the unit runs it.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import collections.abc
import contextlib
import pathlib
import types
import typing
from collections import Counter

from src.tgparser import __main__ as entry
from src.tgparser.core import notify, pipeline, registry, store
from src.tgparser.core.config import cfg
from src.tgparser.delivery import billing
from src.tgparser.delivery import telegram as bot
from src.tgparser.sources.mail import adapter as mail
from src.tgparser.sources.telegram import adapter as reader
from tests.helpers import patched

ROOT = pathlib.Path(__file__).parent.parent
# Every platform there is: production reads several at once, and some take a
# branch of _wire of their own — the mailbox's /mail, Telegram's and Reddit's
# /add and /remove.
EVERY_SOURCE = sorted(p.parent.name for p in (ROOT / "src/tgparser/sources").glob("*/adapter.py"))


def _hooks(module: types.ModuleType) -> dict[str, object]:
    """The hooks a module leaves for main() to fill in, as they are now: its
    module-level names declared as a Callable. A hook added the same way is
    held to being wired without this file naming it."""
    return {name: getattr(module, name) for name, kind in module.__annotations__.items()
            if typing.get_origin(kind) is collections.abc.Callable}


@contextlib.contextmanager
def _put_back(*modules: types.ModuleType):
    """Whatever main() wires, unwired again after: every other check wires
    the fakes it needs by hand, over the defaults."""
    saved = [(module, dict(vars(module))) for module in modules]
    try:
        yield
    finally:
        for module, names in saved:
            for name, value in names.items():
                if getattr(module, name) is not value:
                    setattr(module, name, value)


def _start(sources: list[str]) -> list[collections.abc.Coroutine]:
    """main() as the unit runs it, as far as the event loop: the settings
    checked, the sources loaded and checked, the hooks wired, and the jobs it
    hands serve() — unstarted, nothing is opened or sent. The database is the
    self-check's own (a second connect() would start an empty one in memory),
    the secrets the sources check for are made up, and the clock LinkedIn's
    silence is measured from is test_linkedin's."""
    jobs: list[collections.abc.Coroutine] = []

    async def serve(*started: collections.abc.Coroutine) -> None:
        jobs.extend(started)

    with patched(cfg, "sources", sources), patched(store, "connect", store.conn), \
            patched(entry, "serve", serve), patched(reader, "SESSION", "session"), \
            patched(mail, "USER", "reader@example.com"), patched(mail, "PASSWORD", "x"), \
            patched(mail, "_li_arm", lambda: None):
        asyncio.run(entry.main())
    return jobs


def test_the_start_wires_every_hook_and_runs_every_loop():
    """__main__.main, which nothing else runs: every check wires the hooks it
    needs by hand, so a hook main() forgot or wired to the wrong function, or
    a loop it no longer starts, passed the deploy gate, and the bot that the
    deploy restarted onto it broke — a command that stops working, or a start
    that dies with the old bot already stopped (R10-003). Here it runs as the
    unit runs it, with every platform there is, up to the event loop."""
    defaults = {(module, name): hook for module in (notify, bot)
                for name, hook in _hooks(module).items()}
    assert {"deliver", "alert", "reposted", "add_source", "source_names"} <= \
        {name for _, name in defaults}, "the hooks are found where they are declared"

    with _put_back(notify, bot):
        jobs = _start(EVERY_SOURCE)
        try:
            for (module, name), default in defaults.items():
                hook = getattr(module, name)
                assert hook is not default and callable(hook), \
                    f"{module.__name__}.{name} is left as it was declared: _wire skips it"
            for name in _hooks(notify):
                assert getattr(notify, name) is getattr(bot, name), \
                    f"the core's {name} is the bot's own {name}"

            # Each answers, and about these sources.
            assert bot.source_names() == EVERY_SOURCE
            assert set(EVERY_SOURCE) <= set(bot.source_reads())
            for report in (bot.describe_sources, bot.sources_legend, bot.source_vitals):
                assert set(report()) <= set(EVERY_SOURCE), report
            assert isinstance(bot.source_titles(), dict)
            assert isinstance(bot.recent_letters(3), list)
            # /add and /remove each reach the source the argument is for, with
            # their own verb. A name no subreddit can have is answered by
            # either verb without asking Reddit, however they are wired.
            assert "не имя сабреддита" in asyncio.run(bot.add_source("r/!"))
            assert "нет в списке" in asyncio.run(bot.drop_source("r/!"))

            # And it runs every loop, and one supervised reader per source,
            # each handing its posts to the pipeline.
            supervised = [job for job in jobs if job.cr_code is registry.supervise.__code__]
            assert [job.cr_frame.f_locals["source"].name for job in supervised] == EVERY_SOURCE
            assert all(job.cr_frame.f_locals["sink"] is pipeline.sink for job in supervised)
            loops = (bot.recap_loop, bot.outbox_loop, billing.loop, pipeline.run,
                     store.prune_loop)
            assert Counter(job.cr_code for job in jobs if job not in supervised) == \
                Counter(loop.__code__ for loop in loops), [job.__qualname__ for job in jobs]
        finally:
            for job in jobs:
                job.close()
