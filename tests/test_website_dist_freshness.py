"""PDF-180 (`B-583`): the website dist-tier arms run only on a FRESH dist.

Every arm builds a synthetic `website/` tree under `tmp_path`, so no Node is
needed. The real-build behaviour (`make website` stamping, a plant without a
rebuild) is driven by the spec's AC4-AC6 in a scratch copy, not here.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, Final

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_website_contract as contract_mod  # noqa: E402
import test_website_diagrams as diagrams_mod  # noqa: E402
import test_website_i18n as i18n_mod  # noqa: E402
from website_dist import (  # noqa: E402
    STAMP_NAME,
    WEBSITE_STALE_REASON,
    DistState,
    dist_state,
    inputs_digest,
    write_stamp,
)

REPO_ROOT: Final[Path] = Path(__file__).resolve().parent.parent
ASSERT_SKIPS: Final[Path] = REPO_ROOT / "scripts" / "assert_skips.py"


def _tree(root: Path, *, stamped: bool = True) -> Path:
    """A synthetic `website/` under `root`; returns its `dist/`."""
    site = root / "website"
    files = {
        "src/pages/index.astro": "<h1>hello</h1>\n",
        "public/robots.txt": "User-agent: *\n",
        "astro.config.mjs": "export default {};\n",
        "package-lock.json": "{}\n",
        "dist/index.html": "<html>built</html>\n",
        "node_modules/x.js": "1\n",
        ".astro/y.json": "{}\n",
    }
    for rel, text in files.items():
        target = site / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    if stamped:
        write_stamp(site / "dist", inputs_digest(site))
    return site / "dist"


def _edit(dist: Path, rel: str) -> None:
    (dist.parent / rel).write_text("changed\n", encoding="utf-8")


def _add(dist: Path, rel: str) -> None:
    (dist.parent / rel).write_text("new\n", encoding="utf-8")


def _delete(dist: Path, rel: str) -> None:
    (dist.parent / rel).unlink()


def _pyc(dist: Path, rel: str) -> None:
    target = dist.parent / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\x00bytecode")


def _schema_only_stamp(dist: Path, rel: str) -> None:
    (dist / STAMP_NAME).write_text(json.dumps({"schema": 1}), encoding="utf-8")


def _garbage_stamp(dist: Path, rel: str) -> None:
    (dist / STAMP_NAME).write_text("not json {", encoding="utf-8")


def _symlink_cycle(dist: Path, rel: str) -> None:
    (dist.parent / rel).symlink_to(dist.parent, target_is_directory=True)


CASES: Final[list[Any]] = [
    pytest.param(_edit, "src/pages/index.astro", DistState.STALE, id="edit-src"),
    pytest.param(_add, "src/pages/extra.astro", DistState.STALE, id="add-src"),
    pytest.param(_delete, "src/pages/index.astro", DistState.STALE, id="delete-src"),
    pytest.param(_edit, "public/robots.txt", DistState.STALE, id="edit-public"),
    pytest.param(_edit, "astro.config.mjs", DistState.STALE, id="edit-config"),
    pytest.param(_edit, "package-lock.json", DistState.STALE, id="edit-lock"),
    pytest.param(_edit, "dist/index.html", DistState.STALE, id="edit-dist-after-stamp"),
    pytest.param(_edit, "node_modules/x.js", DistState.FRESH, id="node-modules-is-not-input"),
    pytest.param(_edit, ".astro/y.json", DistState.FRESH, id="dot-astro-is-not-input"),
    pytest.param(
        _pyc, "scripts/__pycache__/x.pyc", DistState.FRESH, id="pycache-written-after-stamp"
    ),
    pytest.param(_pyc, "scripts/y.pyc", DistState.FRESH, id="stray-pyc-is-not-input"),
    pytest.param(_symlink_cycle, "src/loop", DistState.STALE, id="symlink-cycle-terminates"),
    pytest.param(_delete, "dist/index.html", DistState.ABSENT, id="index-removed"),
    pytest.param(_delete, "dist/" + STAMP_NAME, DistState.UNSTAMPED, id="stamp-removed"),
    pytest.param(_schema_only_stamp, "", DistState.UNSTAMPED, id="stamp-schema-only"),
    pytest.param(_garbage_stamp, "", DistState.UNSTAMPED, id="stamp-not-json"),
]


@pytest.mark.parametrize(("mutate", "rel", "expected"), CASES)
def test_pdf180_dist_state_classifies_each_change(
    tmp_path: Path, mutate: Any, rel: str, expected: DistState
) -> None:
    dist = _tree(tmp_path)
    assert dist_state(dist)[0] is DistState.FRESH  # non-vacuity: starts fresh

    mutate(dist, rel)

    assert dist_state(dist)[0] is expected


def test_pdf180_a_dist_rebuilt_without_the_stamp_is_unstamped(tmp_path: Path) -> None:
    dist = _tree(tmp_path)
    assert dist_state(dist)[0] is DistState.FRESH

    (dist / STAMP_NAME).unlink()  # astro cleans its outDir on every build
    (dist / "index.html").write_text("<html>rebuilt by hand</html>\n", encoding="utf-8")

    assert dist_state(dist)[0] is DistState.UNSTAMPED


GUARD_MODULES: Final[list[Any]] = [
    pytest.param(contract_mod, id="contract"),
    pytest.param(i18n_mod, id="i18n"),
    pytest.param(diagrams_mod, id="diagrams"),
]


@pytest.mark.parametrize("module", GUARD_MODULES)
def test_pdf180_each_require_dist_obeys_the_freshness_verdict(
    module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fresh = _tree(tmp_path / "fresh")
    stale = _tree(tmp_path / "stale")
    _edit(stale, "src/pages/index.astro")
    unstamped = _tree(tmp_path / "unstamped", stamped=False)

    monkeypatch.setattr(module, "DIST_ROOT", fresh)
    monkeypatch.delenv("PDF_TOOLING_WEBSITE_BUILT", raising=False)
    assert module._require_dist() is None
    monkeypatch.setenv("PDF_TOOLING_WEBSITE_BUILT", "1")
    assert module._require_dist() is None

    for dist, word in ((stale, "stale"), (unstamped, "unstamped")):
        monkeypatch.setattr(module, "DIST_ROOT", dist)
        monkeypatch.delenv("PDF_TOOLING_WEBSITE_BUILT", raising=False)
        with pytest.raises(pytest.skip.Exception) as skipped:
            module._require_dist()
        assert str(skipped.value) == WEBSITE_STALE_REASON

        monkeypatch.setenv("PDF_TOOLING_WEBSITE_BUILT", "1")
        with pytest.raises(pytest.fail.Exception) as failed:
            module._require_dist()
        assert "make website" in str(failed.value)
        assert word in str(failed.value)


def _skip_classes() -> dict[str, Any]:
    spec = importlib.util.spec_from_file_location("assert_skips_under_pdf180", ASSERT_SKIPS)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    classes = module.SKIP_CLASSES
    assert isinstance(classes, dict)
    return classes


def test_pdf180_the_stale_reason_lands_in_the_website_not_built_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    classes = _skip_classes()
    monkeypatch.setattr(i18n_mod, "DIST_ROOT", tmp_path / "no-such-dist")
    monkeypatch.delenv("PDF_TOOLING_WEBSITE_BUILT", raising=False)
    with pytest.raises(pytest.skip.Exception) as absent:
        i18n_mod._require_dist()

    for reason in (WEBSITE_STALE_REASON, str(absent.value)):
        claimants = [name for name, pattern in classes.items() if pattern.search(reason)]
        assert claimants == ["website-not-built"]
