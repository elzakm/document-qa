"""Filter logic for MRKT gifts.

Four independent filters that can be freely combined:
  1. Price cap + sort direction  (native API params)
  2. Black backdrop              (native API backdropNames)
  3. Monochrome backdrop         (client-side, curated list)
  4. Beautiful number            (client-side predicate on gift.number)
"""

from typing import Optional

import config
from mrkt_api import Gift, MrktClient


# --------------------------------------------------------------------------
# Filter 4 — beautiful-number predicate
# --------------------------------------------------------------------------

def _digits(n: int) -> list[int]:
    return [int(c) for c in str(n)]


def is_repdigit(n: int) -> bool:
    d = _digits(n)
    return len(d) >= 1 and all(x == d[0] for x in d)


def is_round(n: int) -> bool:
    s = str(n)
    return len(s) >= 2 and s[1:] == "0" * (len(s) - 1)


def is_ascending(n: int) -> bool:
    d = _digits(n)
    return len(d) >= 3 and all(d[i] + 1 == d[i + 1] for i in range(len(d) - 1))


def is_descending(n: int) -> bool:
    d = _digits(n)
    return len(d) >= 3 and all(d[i] - 1 == d[i + 1] for i in range(len(d) - 1))


def is_palindrome(n: int) -> bool:
    s = str(n)
    return len(s) >= 2 and s == s[::-1]


def is_beautiful(n: int, cfg: dict) -> bool:
    if not cfg.get("enabled"):
        return True  # filter disabled → pass all
    checks = []
    if cfg.get("repdigits"):
        checks.append(is_repdigit(n))
    if cfg.get("round"):
        checks.append(is_round(n))
    if cfg.get("low"):
        checks.append(n <= cfg.get("low_threshold", 100))
    if cfg.get("ascending"):
        checks.append(is_ascending(n))
    if cfg.get("descending"):
        checks.append(is_descending(n))
    if cfg.get("palindrome"):
        checks.append(is_palindrome(n))
    return any(checks)


# --------------------------------------------------------------------------
# Build API query + client predicate from a filter settings dict
# --------------------------------------------------------------------------

def build_request(filters: dict) -> tuple[dict, Optional[callable]]:
    """Turn a filters dict (from bot FSM / preset) into (query, predicate).

    filters keys (all optional / falsy means disabled):
        max_price       float | None
        sort_asc        bool  (True = cheapest first)
        black_backdrop  bool
        monochrome      bool
        beautiful       dict  (DEFAULT_BEAUTIFUL_CONFIG shape)
        collection      str   (single collection name filter)
    """
    max_price: Optional[float] = filters.get("max_price")
    sort_asc: bool = filters.get("sort_asc", True)
    black: bool = filters.get("black_backdrop", False)
    mono: bool = filters.get("monochrome", False)
    beautiful_cfg: dict = filters.get("beautiful", config.DEFAULT_BEAUTIFUL_CONFIG)
    collection: Optional[str] = filters.get("collection") or None

    # --- Native filters ---
    backdrop_names: list[str] = []
    if black:
        backdrop_names = config.BLACK_BACKDROPS[:]

    collection_names = [collection] if collection else []

    query = MrktClient.build_query(
        collection_names=collection_names,
        backdrop_names=backdrop_names,
        ordering="Price",
        low_to_high=sort_asc,
        max_price=max_price,
    )

    # --- Client-side predicate ---
    predicates = []

    if mono and not black:
        mono_set = {b.lower() for b in config.MONOCHROME_BACKDROPS}
        predicates.append(lambda g: g.backdrop.lower() in mono_set)

    if beautiful_cfg.get("enabled"):
        predicates.append(
            lambda g, cfg=beautiful_cfg: (
                g.number is not None and is_beautiful(g.number, cfg)
            )
        )

    if predicates:
        def combined(g: Gift, _p=predicates) -> bool:
            return all(p(g) for p in _p)
        return query, combined

    return query, None


def describe_filters(filters: dict) -> str:
    """Return a short human-readable summary of active filters."""
    parts = []
    if filters.get("collection"):
        parts.append(f"Коллекция: {filters['collection']}")
    if filters.get("max_price") is not None:
        direction = "по возрастанию" if filters.get("sort_asc", True) else "по убыванию"
        parts.append(f"Цена ≤ {filters['max_price']} TON ({direction})")
    elif not filters.get("sort_asc", True):
        parts.append("Сортировка: по убыванию цены")
    if filters.get("black_backdrop"):
        parts.append("Фон: чёрный")
    if filters.get("monochrome"):
        parts.append("Фон: монохром")
    b = filters.get("beautiful", {})
    if b.get("enabled"):
        active = [k for k in ("repdigits", "round", "low", "ascending", "descending", "palindrome") if b.get(k)]
        parts.append(f"Красивый номер ({', '.join(active)})")
    return "\n".join(f"• {p}" for p in parts) if parts else "Нет активных фильтров"
