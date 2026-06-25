"""MRKT marketplace API client.

Responsibilities
----------------
* Obtain an auth token by opening the @mrkt mini-app via Pyrogram and
  POSTing the resulting init_data to /auth.
* Cache the token (DB) and auto-refresh on 401/403.
* Fetch gifts from /gifts/saling with pagination + retries/backoff.
* Normalise gift records (the real field names vary, so we probe several).

Run the inspection helper to dump the real response shape:

    python -m mrkt_api inspect
"""

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Optional

from curl_cffi.requests import AsyncSession

import config
import db

log = logging.getLogger("mrkt_api")

_TOKEN_KV_KEY = "mrkt_auth_token"


# --------------------------------------------------------------------------
# Normalised gift record
# --------------------------------------------------------------------------
@dataclass
class Gift:
    gift_id: str
    collection: str
    model: str
    backdrop: str
    symbol: str
    price: Optional[float]
    number: Optional[int]
    link: str
    raw: dict = field(repr=False, default_factory=dict)

    def card(self) -> str:
        """Human-readable card for Telegram (HTML)."""
        price = f"{self.price} TON" if self.price is not None else "—"
        num = f"#{self.number}" if self.number is not None else "—"
        lines = [
            f"<b>{_esc(self.collection)}</b> {num}",
            f"Модель: {_esc(self.model) or '—'}",
            f"Фон: {_esc(self.backdrop) or '—'}",
            f"Символ: {_esc(self.symbol) or '—'}",
            f"Цена: <b>{price}</b>",
        ]
        if self.link:
            lines.append(f'<a href="{self.link}">Открыть на маркете</a>')
        return "\n".join(lines)


def _esc(s: Any) -> str:
    if s is None:
        return ""
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _first(d: dict, *keys, default=None):
    """Return the first present, non-null key from a dict (case-insensitive)."""
    lower = {k.lower(): v for k, v in d.items()}
    for k in keys:
        v = lower.get(k.lower())
        if v is not None:
            return v
    return default


def _to_int(v) -> Optional[int]:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _to_float(v) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def normalise_gift(raw: dict) -> Gift:
    """Map a raw API gift dict onto our Gift dataclass, tolerant of field
    naming differences. Verify the real keys with `inspect` and tweak the
    candidate lists below if needed."""
    gid = _first(raw, "id", "giftId", "nftId", "address", "number", default="")
    collection = _first(raw, "collectionName", "collection", "name", "title", default="")
    model = _first(raw, "modelName", "model", default="")
    backdrop = _first(raw, "backdropName", "backdrop", "background", default="")
    symbol = _first(raw, "symbolName", "symbol", "pattern", default="")
    price = _to_float(_first(raw, "price", "priceTon", "amount", "salePrice"))
    number = _to_int(_first(raw, "number", "mintNumber", "num", "index"))

    # Build a best-effort link.
    slug = _first(raw, "slug", "nftSlug", "shortName")
    if slug:
        link = config.GIFT_LINK_TEMPLATE.format(slug=slug)
    elif collection and number is not None:
        # Many Telegram NFTs resolve at t.me/nft/<Collection>-<number>
        link = config.GIFT_LINK_TEMPLATE.format(
            slug=f"{str(collection).replace(' ', '')}-{number}"
        )
    else:
        link = config.MRKT_APP_LINK

    return Gift(
        gift_id=str(gid),
        collection=str(collection),
        model=str(model),
        backdrop=str(backdrop),
        symbol=str(symbol),
        price=price,
        number=number,
        link=link,
        raw=raw,
    )


# --------------------------------------------------------------------------
# Auth (Pyrogram)
# --------------------------------------------------------------------------
async def fetch_init_data() -> str:
    """Open the @mrkt mini-app via Pyrogram and return decoded init_data."""
    from urllib.parse import unquote
    from pyrogram import Client
    from pyrogram.raw.functions.messages import RequestAppWebView
    from pyrogram.raw.types import InputBotAppShortName, InputUser

    client = Client(
        config.SESSION_NAME,
        api_id=config.TG_API_ID,
        api_hash=config.TG_API_HASH,
        proxy=config.get_pyrogram_proxy(),
    )
    async with client:
        bot_entity = await client.get_users("mrkt")
        peer = await client.resolve_peer("mrkt")
        bot = InputUser(
            user_id=bot_entity.id,
            access_hash=bot_entity.raw.access_hash,
        )
        bot_app = InputBotAppShortName(bot_id=bot, short_name="app")
        web_view = await client.invoke(
            RequestAppWebView(peer=peer, app=bot_app, platform="android")
        )
        init_data = unquote(
            web_view.url.split("tgWebAppData=", 1)[1].split("&tgWebAppVersion", 1)[0]
        )
    return init_data


async def request_new_token() -> str:
    """Get a fresh auth token end-to-end and cache it."""
    log.info("Requesting fresh MRKT auth token ...")
    init_data = await fetch_init_data()
    async with AsyncSession(
        proxies=config.get_requests_proxies(),
        impersonate=config.IMPERSONATE,
        timeout=config.REQUEST_TIMEOUT,
    ) as session:
        resp = await session.post(config.AUTH_URL, json={"data": init_data})
        resp.raise_for_status()
        token = resp.json().get("token")
    if not token:
        raise RuntimeError("Auth succeeded but no token in response.")
    await db.kv_set(_TOKEN_KV_KEY, token)
    log.info("New token cached.")
    return token


# --------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------
class MrktClient:
    """Holds the session + token and exposes high-level queries."""

    def __init__(self):
        self._token: Optional[str] = None
        self._auth_lock = asyncio.Lock()

    async def _get_token(self, force_refresh: bool = False) -> str:
        async with self._auth_lock:
            if not force_refresh:
                if self._token:
                    return self._token
                cached = await db.kv_get(_TOKEN_KV_KEY)
                if cached:
                    self._token = cached
                    return cached
            self._token = await request_new_token()
            return self._token

    def _headers(self, token: str) -> dict:
        return {"Authorization": token, "Referer": "https://cdn.tgmrkt.io/"}

    async def _post(self, url: str, json_data: dict) -> dict:
        """POST with auto re-auth on 401/403 and retry/backoff on transient
        failures."""
        last_exc: Optional[Exception] = None
        for attempt in range(config.MAX_RETRIES):
            token = await self._get_token()
            try:
                async with AsyncSession(
                    proxies=config.get_requests_proxies(),
                    impersonate=config.IMPERSONATE,
                    timeout=config.REQUEST_TIMEOUT,
                ) as session:
                    resp = await session.post(
                        url, json=json_data, headers=self._headers(token)
                    )

                if resp.status_code in (401, 403):
                    log.warning("Auth expired (HTTP %s) — refreshing token.",
                                resp.status_code)
                    await self._get_token(force_refresh=True)
                    continue  # retry immediately with the new token

                if resp.status_code == 429:
                    wait = config.BACKOFF_BASE ** (attempt + 1)
                    log.warning("Rate limited (429). Backing off %.1fs.", wait)
                    await asyncio.sleep(wait)
                    continue

                resp.raise_for_status()
                return resp.json()

            except Exception as exc:  # noqa: BLE001 — we want to retry broadly
                last_exc = exc
                wait = config.BACKOFF_BASE ** (attempt + 1)
                log.warning("Request error (attempt %d/%d): %s — retry in %.1fs",
                            attempt + 1, config.MAX_RETRIES, exc, wait)
                await asyncio.sleep(wait)

        raise RuntimeError(f"Request to {url} failed after retries") from last_exc

    @staticmethod
    def build_query(
        *,
        collection_names: Optional[list[str]] = None,
        model_names: Optional[list[str]] = None,
        backdrop_names: Optional[list[str]] = None,
        symbol_names: Optional[list[str]] = None,
        ordering: str = "Price",
        low_to_high: bool = True,
        max_price: Optional[float] = None,
        min_price: Optional[float] = None,
        number: Optional[int] = None,
        cursor: str = "",
        count: int = config.PAGE_LIMIT,
    ) -> dict:
        return {
            "collectionNames": collection_names or [],
            "modelNames": model_names or [],
            "backdropNames": backdrop_names or [],
            "symbolNames": symbol_names or [],
            "ordering": ordering,
            "lowToHigh": low_to_high,
            "maxPrice": max_price,
            "minPrice": min_price,
            "mintable": None,
            "number": number,
            "count": count,
            "cursor": cursor,
            "query": None,
            "promotedFirst": False,
        }

    async def fetch_page(self, query: dict) -> tuple[list[Gift], Optional[str], dict]:
        """Single page. Returns (gifts, next_cursor, raw_response)."""
        data = await self._post(config.SALING_URL, query)
        raw_gifts = data.get("gifts") or data.get("items") or []
        cursor = data.get("cursor")
        gifts = [normalise_gift(g) for g in raw_gifts]
        return gifts, cursor, data

    async def fetch_saling(
        self,
        query: dict,
        *,
        max_items: int = 200,
        client_predicate=None,
    ) -> list[Gift]:
        """Paginate /gifts/saling.

        client_predicate: optional callable(Gift) -> bool applied client-side
        (used by monochrome / beautiful-number filters). Pagination keeps
        going until max_items kept, pages exhausted, or the safety ceiling.
        """
        kept: list[Gift] = []
        cursor = query.get("cursor", "") or ""
        for page in range(config.MAX_PAGES_PER_QUERY):
            query = {**query, "cursor": cursor}
            gifts, cursor, _ = await self.fetch_page(query)
            if not gifts:
                break
            for g in gifts:
                if client_predicate is None or client_predicate(g):
                    kept.append(g)
                    if len(kept) >= max_items:
                        return kept
            if not cursor:  # None or "" → no more pages
                break
            await asyncio.sleep(config.PAGE_DELAY)
        return kept


# --------------------------------------------------------------------------
# Inspection CLI: `python -m mrkt_api inspect`
# --------------------------------------------------------------------------
async def _inspect():
    """Dump the raw structure of one page and the distinct facet names so you
    can confirm field names / backdrop labels for the config lists."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    config.validate()
    await db.init()
    client = MrktClient()
    query = client.build_query(count=config.PAGE_LIMIT, ordering="Price")
    gifts, cursor, raw = await client.fetch_page(query)

    print("\n=== RAW RESPONSE TOP-LEVEL KEYS ===")
    print(list(raw.keys()))

    sample = (raw.get("gifts") or raw.get("items") or [])
    if sample:
        print("\n=== FIRST RAW GIFT (verify field names against normalise_gift) ===")
        print(json.dumps(sample[0], indent=2, ensure_ascii=False))

    print("\n=== DISTINCT FACET VALUES IN THIS PAGE ===")
    facets = {"backdrop": set(), "model": set(), "symbol": set(), "collection": set()}
    for g in gifts:
        facets["backdrop"].add(g.backdrop)
        facets["model"].add(g.model)
        facets["symbol"].add(g.symbol)
        facets["collection"].add(g.collection)
    for k, v in facets.items():
        print(f"{k:12}: {sorted(x for x in v if x)}")

    print(f"\nnext cursor: {cursor!r}")
    print("\nUpdate config.BLACK_BACKDROPS / MONOCHROME_BACKDROPS using the "
          "backdrop names above.")


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "inspect":
        asyncio.run(_inspect())
    else:
        print("Usage: python -m mrkt_api inspect")
