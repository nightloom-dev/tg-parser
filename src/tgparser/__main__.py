"""Entry point. One process, one event loop, six long-running tasks."""

import asyncio
import logging

from . import bot, config, db, pipeline, reader


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s"
    )
    config.validate()
    db.connect()

    # Bot commands manage the reader's source list.
    bot.add_source = reader.add
    bot.drop_source = reader.drop

    await reader.init().start()
    me = await reader.client.get_me()
    logging.info("reader signed in as %s", me.username or me.id)

    await asyncio.gather(
        bot.dp.start_polling(bot.bot, handle_signals=False),
        reader.client.run_until_disconnected(),
        reader.poll_loop(),
        reader.sweep_loop(),
        pipeline.run(),
        bot.recap_loop(),
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
