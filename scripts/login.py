"""Run once, locally, to mint TG_SESSION. The VPS never sees a phone prompt.

    uv run python scripts/login.py
"""

import os

from telethon import TelegramClient
from telethon.sessions import StringSession

api_id = int(input("api_id: ").strip() or os.environ.get("TG_API_ID", "0"))
api_hash = input("api_hash: ").strip() or os.environ.get("TG_API_HASH", "")

with TelegramClient(StringSession(), api_id, api_hash) as client:
    print("\nTG_SESSION=" + client.session.save())
