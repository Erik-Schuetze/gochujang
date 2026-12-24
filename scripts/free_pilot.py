#!/usr/bin/env python3
"""Compatibility entry point for existing python3 -I scripts/free_pilot.py calls."""
import os
import sys
from pathlib import Path

cli = Path(__file__).resolve().parents[1] / "bin" / "gochujang"
os.execv(cli, [str(cli), "free-pilot", *sys.argv[1:]])
