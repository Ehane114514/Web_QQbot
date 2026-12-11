# -*- coding: utf-8 -*-
"""lark_bridge engine — re-exports scripts/qq_lark.py."""
import pathlib
import sys

_SCRIPTS = str(pathlib.Path(__file__).resolve().parents[2] / "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

from qq_lark import *  # noqa: F401,F403
