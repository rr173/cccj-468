#!/usr/bin/env python3
"""Conventional root entry point for the Weight Lab HTTP API.

Environment:
    WEIGHT_LAB_DB   SQLite path (default: weight_lab.db)
    WEIGHT_LAB_HOST bind host (default: 127.0.0.1)
    WEIGHT_LAB_PORT bind port (default: 8000)
"""

from __future__ import annotations

import os

from weight_lab.api import serve

if __name__ == "__main__":
    serve(
        database=os.environ.get("WEIGHT_LAB_DB", "weight_lab.db"),
        host=os.environ.get("WEIGHT_LAB_HOST", "127.0.0.1"),
        port=int(os.environ.get("WEIGHT_LAB_PORT", "8000")),
    )
