#!/usr/bin/env python3
"""
Run Meme AI Studio: the Sanic app (memegen API + /studio UI).

Usage:
  python run_meme_studio.py

Loads environment from .env in the repository root (same directory as this file).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

from app import settings
from app.main import app

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5100"))
    app.run(
        host="0.0.0.0",
        port=port,
        debug=settings.DEBUG,
        auto_reload=settings.DEBUG,
        access_log=False,
        motd=False,
        fast=not settings.DEBUG,
    )
