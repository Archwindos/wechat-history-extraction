"""Locate the pinned upstream parsers in source and frozen builds."""

from pathlib import Path
import sys

WORKSPACE = Path(__file__).resolve().parents[1]
UPSTREAM = (Path(sys._MEIPASS) / "upstream" if getattr(sys, "frozen", False)
            else WORKSPACE / "vendor/wechat-decrypt")
sys.path.insert(0, str(UPSTREAM))
sys.path.insert(0, str(UPSTREAM / "scripts" / "common"))

import appmsg
import message
