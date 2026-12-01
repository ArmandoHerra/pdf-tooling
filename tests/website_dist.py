"""Build-stamp helper for the website dist tier (PDF-180, `B-583`).

The dist-tier arms in `test_website_contract.py`, `test_website_i18n.py` and
`test_website_diagrams.py` read whatever gitignored `website/dist` exists. This
module lets them tell a dist built from the CURRENT `website/` inputs from one
that is not:

* `make website` takes `inputs_digest()` BEFORE the build, runs the build, then
  calls `write_stamp()` (this file's `__main__`), which records the inputs
  digest and a digest of the dist it produced inside `dist/`.
* `dist_state()` recomputes both digests and classifies the dist as ABSENT,
  UNSTAMPED, STALE or FRESH. Only FRESH may run the arms.

A content digest is used instead of mtimes on purpose: an extraction, `cp -p`
or clock skew can make an older source look newer, which is a false green. A
digest has no false green. The stamp lives inside `dist/`, which is gitignored,
and astro cleans its outDir on every build, so a manual build can only ever
leave the dist UNSTAMPED, never wrongly FRESH.

Stdlib only: `make website` runs it as a script.
"""

from __future__ import annotations

import argparse
import enum
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Final

#: Top-level directories of `website/` that are build outputs, not inputs.
EXCLUDED_DIRS: Final[tuple[str, ...]] = ("dist", "node_modules", ".astro")

#: The stamp's file name inside `dist/`.
STAMP_NAME: Final[str] = ".pdf-tooling-build-stamp.json"

#: Skip reason for a dist that exists but is not provably built from the
#: current inputs. It carries the `website not built` census token, so
#: `scripts/assert_skips.py` classifies it as `website-not-built`.
WEBSITE_STALE_REASON: Final[str] = (
    "website not built from the current website/ inputs "
    "(dist is stale or carries no build stamp); run `make website`"
)


class DistState(enum.Enum):
    ABSENT = "absent"
    UNSTAMPED = "unstamped"
    STALE = "stale"
    FRESH = "fresh"


def _entries(
    root: Path, *, skip_top: tuple[str, ...], skip_name: str | None, skip_bytecode: bool
) -> list[tuple[str, bytes]]:
    """(posix relpath, content digest) for every input, sorted by relpath.

    Never follows a directory symlink (a cycle would not terminate): a symlinked
    directory contributes its link target text instead of its content. A symlink
    to a file is hashed as that file; a broken link is not an input. With
    `skip_bytecode`, `__pycache__` directories (at any depth) and `*.pyc` are not
    inputs: a test run itself writes them after the digest is taken."""
    found: list[tuple[str, bytes]] = []
    for current, dirs, names in os.walk(root, followlinks=False):
        here = Path(current)
        pruned = {d for d in dirs if skip_bytecode and d == "__pycache__"}
        if here == root:
            pruned |= {d for d in dirs if d in skip_top}
        dirs[:] = sorted(d for d in dirs if d not in pruned)
        for name in dirs:
            path = here / name
            if path.is_symlink():
                rel = path.relative_to(root).as_posix()
                found.append((rel, hashlib.sha256(os.readlink(path).encode()).digest()))
        for name in names:
            path = here / name
            rel = path.relative_to(root).as_posix()
            if skip_name is not None and rel == skip_name:
                continue
            if skip_bytecode and name.endswith(".pyc"):
                continue
            if path.is_file():  # follows a file symlink; a broken link is not an input
                found.append((rel, hashlib.sha256(path.read_bytes()).digest()))
    found.sort(key=lambda pair: pair[0])
    return found


def _digest(
    root: Path, *, skip_top: tuple[str, ...], skip_name: str | None, skip_bytecode: bool
) -> str:
    outer = hashlib.sha256()
    for rel, inner in _entries(
        root, skip_top=skip_top, skip_name=skip_name, skip_bytecode=skip_bytecode
    ):
        outer.update(rel.encode("utf-8") + b"\0" + inner)
    return outer.hexdigest()


def inputs_digest(website_root: Path) -> str:
    """sha256 over every file under `website_root` except the build outputs."""
    return _digest(website_root, skip_top=EXCLUDED_DIRS, skip_name=None, skip_bytecode=True)


def dist_digest(dist_root: Path) -> str:
    """sha256 over every file under `dist_root` except the stamp itself."""
    return _digest(dist_root, skip_top=(), skip_name=STAMP_NAME, skip_bytecode=False)


def write_stamp(dist_root: Path, inputs: str) -> None:
    stamp = {"schema": 1, "inputs_sha256": inputs, "dist_sha256": dist_digest(dist_root)}
    (dist_root / STAMP_NAME).write_text(json.dumps(stamp, sort_keys=True) + "\n", encoding="utf-8")


def _read_stamp(dist_root: Path) -> tuple[str, str] | None:
    try:
        loaded = json.loads((dist_root / STAMP_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(loaded, dict):
        return None
    inputs, dist = loaded.get("inputs_sha256"), loaded.get("dist_sha256")
    if not isinstance(inputs, str) or not isinstance(dist, str):
        return None
    return inputs, dist


def dist_state(dist_root: Path) -> tuple[DistState, str]:
    """Classify `dist_root` against `dist_root.parent`'s inputs. Never raises on
    a malformed stamp: that is UNSTAMPED."""
    if not (dist_root / "index.html").is_file():
        return DistState.ABSENT, "website/dist/index.html does not exist"
    stamp = _read_stamp(dist_root)
    if stamp is None:
        return DistState.UNSTAMPED, f"no readable {STAMP_NAME}"
    stamped_inputs, stamped_dist = stamp
    differing: list[str] = []
    if stamped_inputs != inputs_digest(dist_root.parent):
        differing.append("website/ inputs changed since the build")
    if stamped_dist != dist_digest(dist_root):
        differing.append("dist content changed since the build")
    if differing:
        return DistState.STALE, "; ".join(differing)
    return DistState.FRESH, "stamp matches inputs and dist"


def stale_failure_message(state: DistState, detail: str) -> str:
    return (
        f"PDF_TOOLING_WEBSITE_BUILT is set but website/dist is {state.value} against its "
        f"inputs ({detail}) -- rebuild: run `make website`"
    )


def _main(argv: list[str]) -> int:
    default_site = Path(__file__).resolve().parent.parent / "website"
    parser = argparse.ArgumentParser(description="website dist build stamp (PDF-180)")
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("inputs-digest", help="print the inputs digest")
    one.add_argument("--website", type=Path, default=default_site)
    two = sub.add_parser("stamp", help="write the build stamp into <website>/dist")
    two.add_argument("--inputs-digest", required=True, dest="inputs")
    two.add_argument("--website", type=Path, default=default_site)
    args = parser.parse_args(argv)
    if args.command == "inputs-digest":
        print(inputs_digest(args.website))
        return 0
    write_stamp(args.website / "dist", args.inputs)
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
