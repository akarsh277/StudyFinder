import hashlib
import os
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

BOT_TOKEN: str = os.getenv("BOT_TOKEN", "")
CHIEF_TELEGRAM_ID_RAW = os.getenv("CHIEF_TELEGRAM_ID", "0")

try:
    CHIEF_TELEGRAM_ID: int = int(CHIEF_TELEGRAM_ID_RAW)
except ValueError:
    CHIEF_TELEGRAM_ID = 0

DATABASE_URL: str = os.getenv(
    "DATABASE_URL",
    "postgresql://postgres:postgres@localhost:5432/studyfind"
)

# Optional webhook configuration (auto-detected on Render via RENDER_EXTERNAL_URL)
WEBHOOK_URL: str = (
    os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL") or ""
).strip().rstrip("/")
WEBHOOK_PATH: str = os.getenv("WEBHOOK_PATH", "webhook").strip("/") or "webhook"
_raw_secret = os.getenv("WEBHOOK_SECRET", "").strip()
WEBHOOK_SECRET: str = (
    _raw_secret
    if _raw_secret
    else (hashlib.sha256(f"studyfind:{BOT_TOKEN}".encode("utf-8")).hexdigest()[:32] if BOT_TOKEN else "")
)
