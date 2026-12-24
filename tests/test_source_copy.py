"""B-607 -- copying the live source tree must survive a vanishing ``.pyc`` file."""

from __future__ import annotations

import ast
import shutil
from pathlib import Path
from typing import Final

import pytest

from source_copy import copy_source_tree

TESTS_DIR: Final[Path] = Path(__file__).resolve().parent
#: The names the test modules give the live source trees.
LIVE_TREES: Final[frozenset[str]] = frozenset(
    {
        "SRC",
        "SRC_ROOT",
        "SRC_DIR",
        "_SRC_DIR",
        "OPS",
        "OPS_DIR",
        "_OPS_DIR",
        "ADAPTERS",
        "PDF_TOOLING_SRC",
    }
)


def _tree_with_a_vanished_pyc(root: Path) -> Path:
    """A package whose ``__pycache__`` lists a file that cannot be opened: a
    dangling symlink fails exactly as a temporary ``.pyc`` removed mid-copy does."""
    package = root / "package"
    cache = package / "__pycache__"
    cache.mkdir(parents=True)
    (package / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
    (cache / "module.cpython-313.pyc.140704828750368").symlink_to(root / "gone")
    return package


def test_the_copy_survives_a_vanished_pyc(tmp_path: Path) -> None:
    package = _tree_with_a_vanished_pyc(tmp_path)
    with pytest.raises(shutil.Error):  # control: the plain copy does fail on this tree
        shutil.copytree(package, tmp_path / "plain")
    copy_source_tree(package, tmp_path / "copy")
    assert [path.name for path in (tmp_path / "copy").iterdir()] == ["module.py"]


def _plain_live_copies(source: str) -> list[int]:
    """Lines that call ``copytree`` directly on a live source tree: the copied path
    names one of ``LIVE_TREES`` or spells the ``"src"`` directory."""
    lines = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        called = node.func.attr if isinstance(node.func, ast.Attribute) else node.func
        if isinstance(called, ast.Name):
            called = called.id
        copied = node.args[:1] or [word.value for word in node.keywords if word.arg == "src"]
        if called == "copytree" and any(
            (isinstance(part, ast.Name) and part.id in LIVE_TREES)
            or (isinstance(part, ast.Constant) and part.value == "src")
            for path in copied
            for part in ast.walk(path)
        ):
            lines.append(node.lineno)
    return lines


@pytest.mark.parametrize(
    ("call", "flagged"),
    [
        ("shutil.copytree(SRC, x)", True),
        ("shutil.copytree(SRC_ROOT, x)", True),
        ('shutil.copytree(SRC / "pdf_tooling", x)', True),
        ('shutil.copytree(REPO_ROOT / "src", x)', True),
        ("shutil.copytree(src=SRC, dst=x)", True),
        ("copytree(SRC, x)", True),
        ("shutil.copytree(fixtures, x)", False),
        ("copy_source_tree(SRC, x)", False),
    ],
)
def test_the_scan_recognises_a_direct_copy(call: str, flagged: bool) -> None:
    assert bool(_plain_live_copies(call)) is flagged


def test_no_test_copies_a_live_source_tree_directly() -> None:
    found = {
        str(path.relative_to(TESTS_DIR)): lines
        for path in sorted(TESTS_DIR.rglob("*.py"))
        if (lines := _plain_live_copies(path.read_text(encoding="utf-8")))
    }
    assert found == {}, f"use source_copy.copy_source_tree instead: {found}"
