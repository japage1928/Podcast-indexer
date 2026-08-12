#!/usr/bin/env python3
"""Entry point.

    python3 main.py sync
    python3 main.py search "the thing you half remember hearing"

Everything real lives in the podcast_indexer package; this file only wires up
the CLI so `python3 main.py` works from a fresh clone with no install step.
"""

from __future__ import annotations

import sys

from podcast_indexer.cli import main

if __name__ == "__main__":
    sys.exit(main())
