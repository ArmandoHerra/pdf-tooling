#!/usr/bin/env python3
"""Assert the built sdist and wheel BOTH carry the license files, and (PDF-58)
that the wheel declares exactly the two canonical console-script entry points.

PLAN.md §11: "LICENSE, NOTICE, and THIRD_PARTY_LICENSES are included in both
artifacts." This asserts it by READING the archives, never by trusting the build
backend's include configuration to have stayed correct — a packaging config can
silently stop matching a file (a renamed target, a changed include glob) and the
build still succeeds. Stdlib only, so it runs under `uv run --no-project`.

PDF-58 D2/AC3/AC4. The oracle for "the deprecated console scripts are gone from
the distribution" is a LOCALLY BUILT wheel, never PyPI (X-703, B-250) -- wired
in here because `uv build` inside the test suite is slow, and this script
already reads archives instead of trusting `pyproject.toml`. Three
non-vacuity rules, each closing a way this could pass while being wrong:

  * absence of an artifact is a FAILURE, never a pass (pre-existing, below);
  * MORE THAN ONE wheel or sdist in `dist/` is a FAILURE, not a `[0]`
    selection (F3) -- `uv build` does not clear `dist/`, only `make clean`
    does, so a stale pre-removal wheel left beside a fresh one could
    otherwise make this exact check pass over the wrong bytes;
  * the two CANONICAL scripts are asserted PRESENT before the two deprecated
    ones are asserted ABSENT, in the same arm -- an absence-only check passes
    against an empty `[console_scripts]` section too.

PDF-124 D4. Nothing read `[project.urls]` or `keywords` before, and the
publish-time `twine check` validates the FORM of the metadata, not its CONTENT,
so a build that dropped the project links or the keywords would still publish.
The built wheel's `METADATA` and the sdist's `PKG-INFO` must carry exactly the
`Project-URL` set (in declaration order) and the `Keywords` that `pyproject.toml`
declares. A missing header is a failure, never a pass.
"""

from __future__ import annotations

import configparser
import glob
import os
import re
import sys
import tarfile
import tomllib
import zipfile
from email.parser import HeaderParser
from pathlib import Path

REQUIRED = ("LICENSE", "NOTICE", "THIRD_PARTY_LICENSES")

#: PDF-58 D2/D7. After the removal, [project.scripts] declares exactly these
#: two keys, both pointed at the one canonical target.
EXPECTED_CONSOLE_SCRIPTS = {
    "pdftooling": "pdf_tooling.cli.main:main",
    "pdf-tooling": "pdf_tooling.cli.main:main",
}
#: PDF-58 D2. The shim module the sdist must no longer carry, as a path
#: suffix (the sdist's top-level directory name is the version-qualified
#: distribution name, not fixed across builds).
REMOVED_SDIST_MEMBER_SUFFIX = "src/pdf_tooling/cli/deprecated.py"

#: PDF-124 D4. Anchored on this file, never on the CWD.
PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"

#: PDF-178 D3. The release `build` job sets this to the path of the file that pins
#: the build backend; when it is set, the built wheel must prove that backend.
BUILD_CONSTRAINT_ENV = "UV_BUILD_CONSTRAINT"
_BACKEND_PIN = re.compile(r"hatchling==(\d+(?:\.\d+)*)")


def check_metadata(label: str, headers_text: str) -> list[str]:
    """PDF-124 D4. Compare one artifact's core-metadata headers to `pyproject.toml`."""
    with PYPROJECT.open("rb") as handle:
        project = tomllib.load(handle)["project"]
    declared_urls = list(project["urls"].items())
    declared_keywords = sorted(project["keywords"])
    headers = HeaderParser().parsestr(headers_text)
    problems: list[str] = []

    got_urls: list[tuple[str, str]] = []
    for raw in headers.get_all("Project-URL") or []:
        name, _, url = raw.partition(", ")
        got_urls.append((name, url))
    if not got_urls:
        problems.append(f"{label}: no Project-URL headers at all")
    got_by_name = dict(got_urls)
    for name, url in declared_urls:
        if name not in got_by_name:
            problems.append(f"{label}: Project-URL {name!r} missing")
        elif got_by_name[name] != url:
            problems.append(
                f"{label}: Project-URL {name!r} differs: got {got_by_name[name]!r}, "
                f"declared {url!r}"
            )
    declared_names = {name for name, _ in declared_urls}
    for name, _ in got_urls:
        if name not in declared_names:
            problems.append(f"{label}: Project-URL {name!r} unexpected")
    if not problems and got_urls != declared_urls:
        problems.append(
            f"{label}: Project-URL order differs: got {[n for n, _ in got_urls]}, "
            f"declared {[n for n, _ in declared_urls]}"
        )

    keywords_header = headers.get("Keywords")
    if keywords_header is None:
        problems.append(f"{label}: Keywords header missing")
    else:
        got_keywords = keywords_header.split(",")
        if sorted(got_keywords) != declared_keywords or len(got_keywords) != len(declared_keywords):
            missing_kw = sorted(set(declared_keywords) - set(got_keywords))
            extra_kw = sorted(set(got_keywords) - set(declared_keywords))
            problems.append(
                f"{label}: Keywords differ: missing {missing_kw}, unexpected {extra_kw}, "
                f"got {len(got_keywords)} of {len(declared_keywords)}"
            )
    return problems


def check_build_backend(wheel_text: str | None, constraint_text: str) -> list[str]:
    """PDF-178 D3. The wheel's `Generator:` must be the one backend the constraint pins.

    `constraint_text` must hold exactly one requirement once comments and blank
    lines are stripped, and it must be an exact `hatchling==X.Y.Z`. A missing
    `WHEEL` member or `Generator` header is a problem, never a pass.
    """
    requirements = [
        line
        for line in (raw.split("#", 1)[0].strip() for raw in constraint_text.splitlines())
        if line
    ]
    if len(requirements) != 1:
        return [f"build constraint must hold exactly one requirement, found {requirements!r}"]
    match = _BACKEND_PIN.fullmatch(requirements[0])
    if match is None:
        return [f"build constraint {requirements[0]!r} is not an exact hatchling==X.Y.Z pin"]
    expected = f"hatchling {match.group(1)}"
    if wheel_text is None:
        return ["wheel carries no *.dist-info/WHEEL member to read the build backend from"]
    generator = HeaderParser().parsestr(wheel_text).get("Generator")
    if generator is None:
        return ["wheel WHEEL carries no Generator header"]
    if generator != expected:
        return [
            f"wheel Generator is {generator!r}; the pin {requirements[0]!r} expects {expected!r}"
        ]
    return []


def main() -> int:
    wheels = glob.glob("dist/*.whl")
    sdists = glob.glob("dist/*.tar.gz")
    if not wheels or not sdists:
        print(
            f"assert_artifacts: expected both a wheel and an sdist in dist/, got {wheels + sdists}",
            file=sys.stderr,
        )
        return 1
    if len(wheels) > 1 or len(sdists) > 1:
        # F3. `uv build` does not clear dist/, only `make clean` does. A
        # stale wheel/sdist left over from before a removal makes `[0]` an
        # ARBITRARY choice -- exactly how an absence assertion can go green
        # over the wrong bytes. Multiplicity is a failure, never a selection.
        print(
            "assert_artifacts: FAILED -- more than one wheel or sdist in dist/; "
            f"run `make clean && make build` first. wheels={sorted(wheels)} "
            f"sdists={sorted(sdists)}",
            file=sys.stderr,
        )
        return 1

    wheel_path, sdist_path = wheels[0], sdists[0]

    with zipfile.ZipFile(wheel_path) as zf:
        wheel_names = zf.namelist()
        entry_points_member = next(
            (name for name in wheel_names if name.endswith(".dist-info/entry_points.txt")),
            None,
        )
        entry_points_text = (
            zf.read(entry_points_member).decode("utf-8") if entry_points_member else ""
        )
        metadata_member = next(
            (name for name in wheel_names if name.endswith(".dist-info/METADATA")), None
        )
        wheel_metadata = zf.read(metadata_member).decode("utf-8") if metadata_member else None
        wheel_member = next(
            (name for name in wheel_names if name.endswith(".dist-info/WHEEL")), None
        )
        wheel_file_text = zf.read(wheel_member).decode("utf-8") if wheel_member else None
    with tarfile.open(sdist_path) as tf:
        sdist_names = tf.getnames()
        pkg_info_member = next(
            (n for n in sdist_names if n.count("/") == 1 and n.endswith("/PKG-INFO")), None
        )
        pkg_info_file = tf.extractfile(pkg_info_member) if pkg_info_member else None
        sdist_metadata = pkg_info_file.read().decode("utf-8") if pkg_info_file else None

    missing: list[str] = []
    for name in REQUIRED:
        if not any(p.rsplit("/", 1)[-1] == name for p in wheel_names):
            missing.append(f"{name} missing from wheel {wheel_path}")
        if not any(p.rsplit("/", 1)[-1] == name for p in sdist_names):
            missing.append(f"{name} missing from sdist {sdist_path}")

    # PDF-58 AC3/AC4 -- the console-script entry points, read from the wheel.
    if entry_points_member is None:
        missing.append(f"no *.dist-info/entry_points.txt found in wheel {wheel_path}")
    else:
        parser = configparser.ConfigParser()
        parser.read_string(entry_points_text)
        console_scripts = (
            dict(parser["console_scripts"]) if parser.has_section("console_scripts") else {}
        )
        # AC4 -- the two canonical scripts are present, asserted BEFORE the
        # absence check below, in the same arm: an absence-only check would
        # pass against an empty [console_scripts] section too.
        for script_name, target in EXPECTED_CONSOLE_SCRIPTS.items():
            actual = console_scripts.get(script_name)
            if actual != target:
                missing.append(
                    f"wheel entry_points.txt [console_scripts] {script_name!r} is "
                    f"{actual!r}, expected {target!r}"
                )
        # AC3 -- exactly the two canonical scripts, no fewer and no more.
        extra = sorted(set(console_scripts) - set(EXPECTED_CONSOLE_SCRIPTS))
        if extra:
            missing.append(
                f"wheel entry_points.txt [console_scripts] declares unexpected "
                f"key(s) {extra}; the deprecated console scripts must be absent"
            )

    # PDF-124 D4 -- the project links and keywords, read from BOTH archives.
    for label, path, text in (
        ("wheel", wheel_path, wheel_metadata),
        ("sdist", sdist_path, sdist_metadata),
    ):
        if text is None:
            missing.append(f"{label} {path}: no METADATA / PKG-INFO found")
        else:
            missing.extend(check_metadata(f"{label} {path}", text))

    # AC3 -- the sdist no longer carries the removed shim module.
    if any(name.endswith(REMOVED_SDIST_MEMBER_SUFFIX) for name in sdist_names):
        missing.append(f"sdist {sdist_path} still carries {REMOVED_SDIST_MEMBER_SUFFIX}")

    # PDF-178 D3 -- the build backend, read back from the wheel against the pin the
    # job set. Unset is an abstention that is printed below, never silent.
    constraint_path = os.environ.get(BUILD_CONSTRAINT_ENV)
    if constraint_path:
        try:
            constraint_text = Path(constraint_path).read_text(encoding="utf-8")
        except OSError as exc:
            missing.append(f"cannot read {BUILD_CONSTRAINT_ENV}={constraint_path!r}: {exc}")
        else:
            missing.extend(check_build_backend(wheel_file_text, constraint_text))

    if missing:
        print("assert_artifacts: FAILED", file=sys.stderr)
        for line in missing:
            print(f"  - {line}", file=sys.stderr)
        print("\nRemedy: add the file to [project] license-files and/or the", file=sys.stderr)
        print("[tool.hatch.build.targets.sdist] include list in pyproject.toml,", file=sys.stderr)
        print(
            "or fix [project.scripts] if a console-script check failed above, or rebuild",
            file=sys.stderr,
        )
        print(
            "(`make clean && make build`) if a Project-URL/Keywords check failed.", file=sys.stderr
        )
        return 1

    print(f"both artifacts carry {', '.join(REQUIRED)}")
    print(f"  wheel: {wheel_path}")
    print(f"  sdist: {sdist_path}")
    print(f"  console_scripts: {sorted(EXPECTED_CONSOLE_SCRIPTS)}")
    print("  metadata: Project-URL set and Keywords match pyproject.toml in both")
    if constraint_path:
        print(f"  build backend: pinned by {constraint_path}, read back from the wheel")
    else:
        print(f"  build backend: not pinned in this job ({BUILD_CONSTRAINT_ENV} unset)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
