"""Shared pytest setup for local source imports.

The standalone `pytest` entrypoint used by the solidification plan may not add
this repository root to sys.path in this environment. Keep tests independent of
PYTHONPATH by inserting the project root explicitly.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ROOT_STR = str(ROOT)
if ROOT_STR not in sys.path:
    sys.path.insert(0, ROOT_STR)
