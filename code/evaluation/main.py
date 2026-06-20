"""Evaluation entrypoint.

This is a thin wrapper so the documented command works:
    python code/evaluation/main.py
"""
from __future__ import annotations

from pathlib import Path
import sys

EVAL_DIR = Path(__file__).resolve().parent
CODE_DIR = EVAL_DIR.parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

from eval_harness import main  # noqa: E402


if __name__ == "__main__":
    main()
