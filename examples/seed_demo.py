#!/usr/bin/env python3
"""Seed the reproducible Weight Lab teaching example.

Usage:
    python examples/seed_demo.py [database-path] [--keep]

The default database is data/weight_lab_demo.db.  Pass --keep to reuse an
existing database instead of resetting it.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from weight_lab.demo import seed_demo  # noqa: E402


def main() -> int:
    args = [arg for arg in sys.argv[1:] if arg != "--keep"]
    keep = "--keep" in sys.argv[1:]
    db_path = args[0] if args else str(ROOT / "data" / "weight_lab_demo.db")
    seed_demo(db_path, reset=not keep)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
