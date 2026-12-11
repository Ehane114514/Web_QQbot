# -*- coding: utf-8 -*-
"""qq_chat_import engine — re-exports scripts/qq_chatimport.py."""
import pathlib
import sys

_SCRIPTS = str(pathlib.Path(__file__).resolve().parents[2] / "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

from qq_chatimport import *  # noqa: F401,F403
