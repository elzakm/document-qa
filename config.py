"""Centralised configuration.

Loads secrets from .env and exposes the editable filter lists
(black backdrops, monochrome backdrops, beautiful-number patterns).

The curated lists below are EDITABLE. Adjust them once you've seen the
real backdrop / model / symbol names that the inspection script
(`python -m mrkt_api inspect`) prints on first run.
"""

import os
from dotenv import load_dotenv

load_dotenv()

# --------------------------------------------------------------------------
# Secrets / credentials (from .env)
# --------------------------------------------------------------------------
BOT_TOKEN: str = os.getenv("BOT_TOKEN", "").strip()
TG_API_ID: int = int(os.getenv("TG_API_ID", "0") or 0)
TG_API_HASH: str = os.getenv("TG_API_HASH", "").strip()
TELEGRAM_USER_ID: int = int(os.getenv("TELEGRAM_USER_ID", "0") or 0)

# Optional proxy, e.g. socks5://user:pass@host:port or http://host:port
PROXY: str = os.getenv("PROXY", "").strip()

# Pyrogram session name (a <name>.session file is created next to the code)
SESSION_NAME: str = os.getenv("SESSION_NAME", "main").strip()

# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------
MRKT_BASE_URL = "https://api.tgmrkt.io/api/v1"
AUTH_URL = f"{MRKT_BASE_URL}/auth"
SALING_URL = f"{MRKT_BASE_URL}/gifts/saling"

# curl_cffi browser impersonation target (helps with TLS fingerprinting /
# Cloudflare in front of the API).
IMPERSONATE = "chrome"

# The market mini-app opens gifts via deep links of this shape. We build a
# best-effort link per gift; adjust if the real scheme differs.
GIFT_LINK_TEMPLATE = "https://t.me/nft/{slug}"   # public NFT page if a slug exists
MRKT_APP_LINK = "https://t.me/mrkt/app"           # fallback: open the market app

# --------------------------------------------------------------------------
# Network behaviour
# --------------------------------------------------------------------------
REQUEST_TIMEOUT = 30          # seconds per HTTP call
MAX_RETRIES = 4               # retries on transient API errors
BACKOFF_BASE = 1.5            # exponential backoff base (seconds)
PAGE_DELAY = 0.8              # delay between paginated requests (rate-limit friendly)
PAGE_LIMIT = 20               # API hard limit per request
MAX_PAGES_PER_QUERY = 25      # safety ceiling so a query can't loop forever

# --------------------------------------------------------------------------
# Monitoring defaults
# --------------------------------------------------------------------------
DEFAULT_MONITOR_INTERVAL = 90        # seconds between monitor sweeps
MIN_MONITOR_INTERVAL = 30            # do not allow anything faster than this
SENT_GIFT_RETENTION_DAYS = 14        # prune dedup table after this many days

# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------
DB_PATH = os.getenv("DB_PATH", "mrkt_bot.db")

# --------------------------------------------------------------------------
# EDITABLE filter vocabularies
# --------------------------------------------------------------------------
# Filter 2 — names that count as a "black" backdrop. The market may use any
# of these; the inspection script will reveal the real ones.
BLACK_BACKDROPS = [
    "Black",
    "Onyx Black",
    "Midnight Black",
    "Pure Black",
]

# Filter 3 — backdrops considered "monochrome" (grayscale family). Superset
# of BLACK_BACKDROPS plus the rest of the grey/white scale.
MONOCHROME_BACKDROPS = [
    "Black",
    "Onyx Black",
    "Midnight Black",
    "Pure Black",
    "White",
    "Pure White",
    "Gray",
    "Grey",
    "Graphite",
    "Onyx",
    "Silver",
    "Smoke",
    "Charcoal",
    "Steel",
]

# Filter 4 — beautiful-number pattern toggles + thresholds (defaults).
# Per-preset overrides live in the database; this is the fallback shape.
DEFAULT_BEAUTIFUL_CONFIG = {
    "enabled": False,
    "repdigits": True,      # 1, 11, 111, 7777 ...
    "round": True,          # 100, 1000, 10000 ...
    "low": True,            # 1..low_threshold
    "low_threshold": 100,
    "ascending": True,      # 123, 1234, 4321 handled by ascending/descending
    "descending": True,
    "palindrome": True,     # 121, 1221, 1331 ...
}


def get_pyrogram_proxy():
    """Parse PROXY into the dict shape Pyrogram expects, or return None.

    Supports schemes: socks5, socks4, http. Pyrogram does NOT support
    MTProto proxies — use a regular SOCKS5/HTTP proxy.
    """
    if not PROXY:
        return None
    from urllib.parse import urlparse

    parsed = urlparse(PROXY)
    if not parsed.scheme or not parsed.hostname:
        raise ValueError(
            f"PROXY is malformed: {PROXY!r}. "
            "Use e.g. socks5://user:pass@host:1080 or http://host:8080"
        )
    proxy = {
        "scheme": parsed.scheme,
        "hostname": parsed.hostname,
        "port": parsed.port,
    }
    if parsed.username:
        proxy["username"] = parsed.username
    if parsed.password:
        proxy["password"] = parsed.password
    return proxy


def get_requests_proxies():
    """Parse PROXY into the dict shape curl_cffi/requests expects, or None."""
    if not PROXY:
        return None
    return {"http": PROXY, "https": PROXY}


def validate():
    """Fail fast with a clear message if required secrets are missing."""
    missing = []
    if not BOT_TOKEN:
        missing.append("BOT_TOKEN")
    if not TG_API_ID:
        missing.append("TG_API_ID")
    if not TG_API_HASH:
        missing.append("TG_API_HASH")
    if not TELEGRAM_USER_ID:
        missing.append("TELEGRAM_USER_ID")
    if missing:
        raise SystemExit(
            "Missing required .env values: " + ", ".join(missing) +
            "\nCopy .env.example to .env and fill them in."
        )
