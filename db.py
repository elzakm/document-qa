"""SQLite storage layer.

Tables
------
kv          — key/value cache (token, monitor state, interval, etc.)
presets     — named filter presets per user
sent_gifts  — deduplication log for monitor notifications
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import aiosqlite

import config

log = logging.getLogger("db")

_conn: Optional[aiosqlite.Connection] = None


async def init():
    global _conn
    _conn = await aiosqlite.connect(config.DB_PATH)
    _conn.row_factory = aiosqlite.Row
    await _conn.executescript("""
        CREATE TABLE IF NOT EXISTS kv (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS presets (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id    INTEGER NOT NULL,
            name       TEXT    NOT NULL,
            filters    TEXT    NOT NULL,
            created_at TEXT    NOT NULL DEFAULT (datetime('now')),
            UNIQUE(user_id, name)
        );

        CREATE TABLE IF NOT EXISTS sent_gifts (
            gift_id    TEXT    NOT NULL,
            user_id    INTEGER NOT NULL,
            sent_at    TEXT    NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (gift_id, user_id)
        );
    """)
    await _conn.commit()
    log.info("DB initialised at %s", config.DB_PATH)


def _db() -> aiosqlite.Connection:
    if _conn is None:
        raise RuntimeError("db.init() has not been called")
    return _conn


# --------------------------------------------------------------------------
# Key/value
# --------------------------------------------------------------------------
async def kv_get(key: str) -> Optional[str]:
    async with _db().execute("SELECT value FROM kv WHERE key = ?", (key,)) as cur:
        row = await cur.fetchone()
    return row["value"] if row else None


async def kv_set(key: str, value: str) -> None:
    await _db().execute(
        "INSERT INTO kv(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    await _db().commit()


async def kv_delete(key: str) -> None:
    await _db().execute("DELETE FROM kv WHERE key = ?", (key,))
    await _db().commit()


# --------------------------------------------------------------------------
# Presets
# --------------------------------------------------------------------------
async def preset_save(user_id: int, name: str, filters: dict) -> None:
    await _db().execute(
        """INSERT INTO presets(user_id, name, filters)
           VALUES(?,?,?)
           ON CONFLICT(user_id, name) DO UPDATE SET filters=excluded.filters""",
        (user_id, name, json.dumps(filters, ensure_ascii=False)),
    )
    await _db().commit()


async def preset_load(user_id: int, name: str) -> Optional[dict]:
    async with _db().execute(
        "SELECT filters FROM presets WHERE user_id=? AND name=?", (user_id, name)
    ) as cur:
        row = await cur.fetchone()
    return json.loads(row["filters"]) if row else None


async def preset_list(user_id: int) -> list[str]:
    async with _db().execute(
        "SELECT name FROM presets WHERE user_id=? ORDER BY created_at", (user_id,)
    ) as cur:
        rows = await cur.fetchall()
    return [r["name"] for r in rows]


async def preset_delete(user_id: int, name: str) -> bool:
    cur = await _db().execute(
        "DELETE FROM presets WHERE user_id=? AND name=?", (user_id, name)
    )
    await _db().commit()
    return cur.rowcount > 0


# --------------------------------------------------------------------------
# Sent-gift deduplication
# --------------------------------------------------------------------------
async def mark_sent(user_id: int, gift_ids: list[str]) -> None:
    now = datetime.now(timezone.utc).isoformat()
    await _db().executemany(
        """INSERT INTO sent_gifts(gift_id, user_id, sent_at) VALUES(?,?,?)
           ON CONFLICT DO NOTHING""",
        [(gid, user_id, now) for gid in gift_ids],
    )
    await _db().commit()


async def filter_new(user_id: int, gift_ids: list[str]) -> list[str]:
    """Return only gift_ids not yet sent to user_id."""
    if not gift_ids:
        return []
    placeholders = ",".join("?" * len(gift_ids))
    async with _db().execute(
        f"SELECT gift_id FROM sent_gifts WHERE user_id=? AND gift_id IN ({placeholders})",
        (user_id, *gift_ids),
    ) as cur:
        already = {r["gift_id"] for r in await cur.fetchall()}
    return [gid for gid in gift_ids if gid not in already]


async def prune_sent(retention_days: int = config.SENT_GIFT_RETENTION_DAYS) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
    cur = await _db().execute("DELETE FROM sent_gifts WHERE sent_at < ?", (cutoff,))
    await _db().commit()
    return cur.rowcount
