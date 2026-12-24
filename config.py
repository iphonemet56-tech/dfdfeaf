import os
from pathlib import Path

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHANNEL_PREVIEW_URL = "https://t.me/s/electronewsboryspil"
POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", "300"))
DATABASE_PATH = Path(__file__).with_name("svitlobot.sqlite3")
