"""Settings, read once from the environment / .env."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

ROOT = Path(__file__).resolve().parent


def _int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else default


BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()

# Comma-separated Telegram user ids allowed to use /stats, /broadcast, /ban.
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}

COOKIES_FILE = os.getenv("COOKIES_FILE", "").strip() or None
DB_PATH = Path(os.getenv("DB_PATH", "") or ROOT / "data" / "bot.db")
DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", "") or ROOT / "downloads")

# Downloads running at once, whole bot. Work is mostly network-bound, so
# 2 per CPU core is a safe default (4 cores -> 8 parallel downloads).
MAX_CONCURRENT = _int("MAX_CONCURRENT", max(2, (os.cpu_count() or 1) * 2))
RATE_LIMIT_PER_MIN = _int("RATE_LIMIT_PER_MIN", 10)  # links per user per minute
MAX_LINKS_PER_MESSAGE = _int("MAX_LINKS_PER_MESSAGE", 3)

# Optional self-hosted https://github.com/tdlib/telegram-bot-api server.
# With it, bots may upload up to 2000 MB instead of 50 MB.
BOT_API_URL = os.getenv("BOT_API_URL", "").strip() or None
MAX_FILE_MB = _int("MAX_FILE_MB", 1950 if BOT_API_URL else 49)
MAX_FILE_BYTES = MAX_FILE_MB * 1024 * 1024

# Postgres connection string. Set it on hosts with a wiped disk (Render, Railway…)
# so users / stats / cache survive restarts. Empty = local SQLite at DB_PATH.
DATABASE_URL = os.getenv("DATABASE_URL", "").strip() or None

# Webhook mode: Telegram pushes updates to WEBHOOK_URL (needed on Render, where a
# webhook request also wakes a sleeping service). Render sets RENDER_EXTERNAL_URL
# automatically, so there it works with no setting. Empty = long polling.
WEBHOOK_URL = (os.getenv("WEBHOOK_URL", "").strip()
               or os.getenv("RENDER_EXTERNAL_URL", "").strip() or None)
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip() or None
# HTTP port for the webhook + /health endpoint (PaaS hosts set PORT).
PORT = _int("PORT", 0)

# "🎞 GIF" button: shown under videos up to this many seconds. 0 disables it.
GIF_MAX_SECONDS = _int("GIF_MAX_SECONDS", 60)

# Public https base URL, used for web dashboard login links. Defaults to the
# webhook URL (on Render: the service URL).
PUBLIC_URL = (os.getenv("PUBLIC_URL", "").strip() or WEBHOOK_URL or "").rstrip("/") or None
