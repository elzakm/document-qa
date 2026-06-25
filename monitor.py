"""Background monitoring task.

Polls /gifts/saling on a configurable interval, applies active filters,
deduplicates against already-sent gift IDs, and pushes notifications.
"""

import asyncio
import logging
from typing import Optional

from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError, TelegramBadRequest

import config
import db
import filters as filters_module
from mrkt_api import MrktClient, Gift

log = logging.getLogger("monitor")

_MONITOR_ENABLED_KEY = "monitor_enabled"
_MONITOR_INTERVAL_KEY = "monitor_interval"
_MONITOR_FILTERS_KEY = "monitor_filters"

_MAX_BATCH = 10  # max gifts to send per sweep


# --------------------------------------------------------------------------
# State helpers (persisted in kv)
# --------------------------------------------------------------------------

async def set_enabled(enabled: bool) -> None:
    await db.kv_set(_MONITOR_ENABLED_KEY, "1" if enabled else "0")


async def is_enabled() -> bool:
    val = await db.kv_get(_MONITOR_ENABLED_KEY)
    return val == "1"


async def set_interval(seconds: int) -> None:
    seconds = max(seconds, config.MIN_MONITOR_INTERVAL)
    await db.kv_set(_MONITOR_INTERVAL_KEY, str(seconds))


async def get_interval() -> int:
    val = await db.kv_get(_MONITOR_INTERVAL_KEY)
    try:
        return max(int(val), config.MIN_MONITOR_INTERVAL)
    except (TypeError, ValueError):
        return config.DEFAULT_MONITOR_INTERVAL


async def set_filters(f: dict) -> None:
    import json
    await db.kv_set(_MONITOR_FILTERS_KEY, json.dumps(f, ensure_ascii=False))


async def get_filters() -> dict:
    import json
    val = await db.kv_get(_MONITOR_FILTERS_KEY)
    if val:
        try:
            return json.loads(val)
        except Exception:
            pass
    return {}


# --------------------------------------------------------------------------
# Single sweep
# --------------------------------------------------------------------------

async def _sweep(bot: Bot, client: MrktClient) -> int:
    """Run one monitor sweep. Returns number of new gifts sent."""
    user_id = config.TELEGRAM_USER_ID
    current_filters = await get_filters()
    query, predicate = filters_module.build_request(current_filters)

    gifts: list[Gift] = await client.fetch_saling(
        query, max_items=_MAX_BATCH * 3, client_predicate=predicate
    )

    if not gifts:
        return 0

    gift_ids = [g.gift_id for g in gifts]
    new_ids = set(await db.filter_new(user_id, gift_ids))
    new_gifts = [g for g in gifts if g.gift_id in new_ids][:_MAX_BATCH]

    if not new_gifts:
        return 0

    log.info("Monitor: %d new gift(s) for user %d", len(new_gifts), user_id)

    header = f"🔔 <b>Новые подарки</b> ({len(new_gifts)}):\n"
    try:
        await bot.send_message(user_id, header, parse_mode="HTML")
        for gift in new_gifts:
            try:
                await bot.send_message(user_id, gift.card(), parse_mode="HTML",
                                       disable_web_page_preview=True)
            except (TelegramBadRequest, TelegramForbiddenError) as e:
                log.warning("Failed to send gift card: %s", e)
    except TelegramForbiddenError:
        log.warning("Bot blocked by user %d — disabling monitor.", user_id)
        await set_enabled(False)
        return 0

    await db.mark_sent(user_id, [g.gift_id for g in new_gifts])
    return len(new_gifts)


# --------------------------------------------------------------------------
# Background loop
# --------------------------------------------------------------------------

async def run(bot: Bot, client: MrktClient) -> None:
    """Infinite loop — meant to be run as an asyncio Task."""
    log.info("Monitor task started.")
    prune_counter = 0
    while True:
        try:
            enabled = await is_enabled()
            if enabled:
                try:
                    sent = await _sweep(bot, client)
                    log.debug("Sweep done, sent=%d", sent)
                except Exception as exc:  # noqa: BLE001
                    log.error("Monitor sweep error: %s", exc, exc_info=True)

                prune_counter += 1
                if prune_counter >= 20:
                    pruned = await db.prune_sent()
                    log.info("Pruned %d old sent_gifts rows.", pruned)
                    prune_counter = 0

            interval = await get_interval()
            await asyncio.sleep(interval)

        except asyncio.CancelledError:
            log.info("Monitor task cancelled.")
            raise
        except Exception as exc:  # noqa: BLE001
            log.error("Unexpected monitor loop error: %s", exc, exc_info=True)
            await asyncio.sleep(config.MIN_MONITOR_INTERVAL)
