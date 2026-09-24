"""Entry point. One process, one event loop, one task per source plus the core.

All the wiring between the three layers happens here and nowhere else: the core
learns how to send a notification, the bot learns which sources exist, and the
sources learn nothing about either.
"""

import asyncio
import functools
import logging

from .core import config, logs, notify, pipeline, profile, registry, store
from .core.config import cfg
from .delivery import telegram as delivery

log = logging.getLogger(__name__)


def _wire(sources: list[registry.Source]) -> None:
    # The core reaches the outside world through these three names, which is
    # the whole reason it never imports aiogram.
    notify.deliver = delivery.deliver
    notify.refresh = delivery.refresh
    notify.alert = delivery.alert
    notify.deliver_forum = delivery.deliver_forum

    # And the bot reaches the sources through these, so /list and /stats can
    # report on platforms this module is the only one to have heard of.
    delivery.source_titles = lambda: registry.titles(sources)
    delivery.describe_sources = lambda: registry.describe(sources)
    delivery.sources_legend = lambda: registry.legend(sources)
    delivery.source_vitals = lambda: registry.vitals(sources)

    # /mail belongs to whichever source keeps a journal of what it read. Only
    # the mailbox does — the others hand everything to the pipeline, which has
    # /stats and /last of its own.
    journalled = [s for s in sources if hasattr(s, "letters")]
    if journalled:
        delivery.recent_letters = journalled[0].letters

    # /add and /remove go to whichever source the argument belongs to: Telegram
    # keeps its chats in the database, Reddit its subreddits. The mailbox has
    # neither — its forums are code, not names.
    if any(hasattr(s, "add") and hasattr(s, "drop") for s in sources):
        delivery.add_source = functools.partial(registry.manage, sources, "add")
        delivery.drop_source = functools.partial(registry.manage, sources, "drop")


async def main() -> None:
    logs.setup()
    config.validate()
    profile.validate()
    delivery.validate()
    store.connect()

    sources = registry.load(cfg.sources)
    for source in sources:
        source.validate()
        # A source with nothing to read starts clean, goes green in /status and
        # produces nothing for ever — an empty Telegram chat list looks exactly
        # like a quiet week. Said once, at startup, where it is still fixable.
        if not registry.titles([source]):
            log.warning(
                "source %s has no feeds — it will read nothing until one is added",
                source.name,
            )
    log.info("sources: %s · feeds: %d",
             ", ".join(s.name for s in sources), len(registry.titles(sources)))

    _wire(sources)

    await asyncio.gather(
        delivery.dp.start_polling(delivery.bot, handle_signals=False),
        delivery.recap_loop(),
        pipeline.run(),
        # Retention belongs to the core: it used to ride on the Telegram sweep,
        # which left a deployment reading anything else pruning nothing.
        store.prune_loop(),
        # One supervised task each: a source that crashes is restarted on its
        # own, and the others never notice.
        *(registry.supervise(source, pipeline.sink) for source in sources),
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
