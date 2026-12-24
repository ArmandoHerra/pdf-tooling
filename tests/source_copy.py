"""One way to copy a live source tree into a scratch directory (B-607).

Another xdist worker can be writing bytecode into ``src/**/__pycache__`` during
the copy. Python writes each ``.pyc`` through a temporary file, and a file that
vanishes between the listing and the copy makes a plain ``shutil.copytree``
raise. No test reads bytecode from its copy, so ``__pycache__`` is left out.
"""

from __future__ import annotations

import shutil
from pathlib import Path


def copy_source_tree(source: Path, destination: Path) -> None:
    """Copy ``source`` to ``destination`` (which must not exist), without bytecode."""
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns("__pycache__"))
