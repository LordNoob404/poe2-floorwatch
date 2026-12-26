#!/usr/bin/env python3
"""Thin entrypoint for the read-only PoE2 FloorWatch debug & agentic CLI."""

from __future__ import annotations

import sys
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from app.cli.main import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
