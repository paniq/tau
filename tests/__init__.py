"""Test package for tau-py.

Importing this package puts ``src/`` on ``sys.path`` so ``tau`` imports work when the
suite is run from the repository root with ``python -m unittest discover``.
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")

for path in (SRC,):
    if path not in sys.path:
        sys.path.insert(0, path)