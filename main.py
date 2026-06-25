"""Entry point. Initialises storage, wires the bot + background monitor,
and starts long-polling.

    python main.py
"""

import asyncio
import logging

from aiogram import Bot

import config
import db
import bot as bot_module
import monitor
from mrkt_api import MrktClient


def setup_logging():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    # Pyrogram is chatty; quiet it down a bit.
    logging.getLogger("pyrogram").setLevel(logging.WARNING)


async def main():
    setup_logging()
    config.validate()
    await db.init()

    client = MrktClient()
    bot_module.set_client(client)

    bot = Bot(token=config.BOT_TOKEN)
    dp = bot_module.build_dispatcher()

    # Warm up the auth token once at startup (and fail loudly if creds are wrong).
    try:
        await client._get_token()
        logging.getLogger("main").info("Auth token ready.")
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("main").warning(
            "Could not obtain auth token at startup: %s. "
            "Will retry on first request.", exc
        )

    # Launch the background monitor.
    monitor_task = asyncio.create_task(monitor.run(bot, client))

    try:
        await dp.start_polling(bot)
    finally:
        monitor_task.cancel()
        try:
            await monitor_task
        except asyncio.CancelledError:
            pass
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
