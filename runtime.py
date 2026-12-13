"""Portable, separate accounts for public market data and synthetic tests."""

import os
from pathlib import Path

FEED = os.getenv("BOT_FEED", "bybit")
if FEED not in {"bybit", "demo"}:
    raise ValueError("BOT_FEED must be bybit or demo")
DATA = Path(os.getenv("BOT_DATA_DIR", Path(__file__).parent / "data")).resolve() / FEED
DATA.mkdir(parents=True, exist_ok=True)

# Account DB paths remain compatible with v13 volumes.
from storage import restore_pending

restore_pending(DATA)
