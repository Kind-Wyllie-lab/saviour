#!/usr/bin/env python3
"""File a session by module group (habitat box) as hard links + index.csv.
The code lives in src/controller/session_groups.py (also behind
Post-Process -> New job -> File by box); see its docstring."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.controller.session_groups import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
