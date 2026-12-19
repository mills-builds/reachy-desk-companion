"""reachy_wake_app: offline "Hey Reachy" wake and "go to sleep" detection for Reachy Mini Wireless.

Uses a vendored copy of openWakeWord 0.6.0 (Apache 2.0) from ./vendor/openwakeword, put on sys.path
here so the robot needs no openWakeWord install and no model downloads.
"""
import sys
from pathlib import Path

_VENDOR = str(Path(__file__).resolve().parent / "vendor")
if _VENDOR not in sys.path:
    sys.path.insert(0, _VENDOR)

__version__ = "0.1.0"
