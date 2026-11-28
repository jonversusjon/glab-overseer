#!/usr/bin/env python3
"""Standalone isolated worker entry for profiled author/fixer invocations."""
import os
import sys

_SCRIPTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from overseer.profile_worker import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
