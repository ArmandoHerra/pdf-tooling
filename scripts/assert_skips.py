#!/usr/bin/env python3
"""Assert engine-gated tests render a VISIBLE SKIP when engines are absent.

PDF-02, consumed by the `without-engines` and `engines-present` CI jobs. Reads
a pytest JUnit XML report and:

  * exits non-zero if any testcase carries <failure> or <error>;
  * counts skips whose reason names an engine and prints the count.

NO LONGER VACUOUS, AS OF PDF-06
--------------------------------
PDF-05 introduced `ports.resolve()`; PDF-06 introduces `@pytest.mark.requires(
engine)` (`tests/conftest.py`) and the PATH-shadowing engine-hiding shim
(`PDF_TOOLING_TEST_HIDE_ENGINES`). This assertion's count is real from PDF-06
onward — it is no longer possible for the `without-engines` job to pass on an
empty input, because at least one engine-gated test (`tests/test_testdata.py`'s
tesseract-recovery arm) now exists and skips visibly whenever the engine is
absent, in addition to the engine-gated arms PDF-05 already shipped in
`tests/test_doctor.py`.

The reason-regex below (`ENGINE_REASON`) was kept rather than replaced with a
marker-based query: `@pytest.mark.requires(engine)`'s own skip reason already
names the engine literally (`"{engine} unavailable (port {port}); install
with: {hint}"` — see `tests/conftest.py::pytest_collection_modifyitems`), so
the regex already matches every marker-driven skip without needing to import
pytest's own marker metadata from a JUnit report, which does not carry it.
Replacing a working, simpler mechanism with a more complex one that answers
the same question was not worth the diff.

B-081 -- THE `type="pytest.xfail"` EXCLUSION (PDF-28)
------------------------------------------------------
`ENGINE_REASON` matches on PROSE, not on why pytest recorded the skip. pytest
serializes an `xfail` outcome as `<skipped type="pytest.xfail" message="...">`
in JUnit XML -- the SAME element shape a real skip uses. If a deliberate
`@pytest.mark.xfail(reason="... engine ...")` ever lands, its reason text can
happen to name an engine, a port class, or the literal word "engine" (e.g.
"StructureEngine port unavailable"), and this script would count it as an
engine-gated SKIP -- under `--expect-zero` (the `engines-present` job) that
reddens the run with a message that blames the wrong thing: it looks like an
engine silently failed to exercise, when the real cause is an unrelated xfail.
The fix excludes any `<skipped type="pytest.xfail">` element from the count
BEFORE the `ENGINE_REASON` regex ever sees it -- see
`tests/test_assert_skips.py` for the red/complement pair that proves this
does not also silence a REAL engine-gated skip (`type="pytest.skip"`, the
shape `tests/conftest.py::pytest_collection_modifyitems` actually emits).
"""

from __future__ import annotations

import argparse
import re
import sys
import xml.etree.ElementTree as ET  # noqa: N817
from pathlib import Path

ENGINE_REASON = re.compile(r"engine|tesseract|soffice|libreoffice", re.IGNORECASE)

# PDF-30 -- THE TWO NEW SKIP CLASSES ARE NAMED, NOT ABSORBED
# ----------------------------------------------------------
# This script has always answered one question -- how many skips are
# engine-gated -- and reported everything else as an unbroken remainder. PDF-30
# adds two skip classes that are neither engine-gated nor noise: an arm that
# needs the maintainer's planning tree (`PDF_TOOLING_PLANNING_DIR`, absent in
# CI by construction) and an arm that needs git history deeper than a shallow
# checkout. Both are legitimately unrunnable in CI and both must stay VISIBLE:
# a skipped arm is never agreement, and a class that disappears into a
# remainder is a class nobody can notice growing.
#
# The census below is REPORTING ONLY. Neither exit-code rule changes, so the
# `engines-present`/`without-engines` jobs behave exactly as they did.
SKIP_CLASSES = {
    "engine-gated": ENGINE_REASON,
    "planning-directory-absent": re.compile(r"planning directory absent", re.IGNORECASE),
    "shallow-clone": re.compile(r"shallow clone", re.IGNORECASE),
    "samples-corpus-absent": re.compile(r"PDF_TOOLING_SAMPLES_DIR", re.IGNORECASE),
    "parallel-session": re.compile(r"parallel session", re.IGNORECASE),
    # PDF-47. The live read of pypi.org's PEP 740 integrity endpoint is opt-in,
    # so its skip is a NAMED, COUNTED class rather than an anonymous remainder.
    #
    # APPENDED, deliberately: this census is first-match-wins, so a class added
    # at the end can only claim skips no earlier class claimed. The reason
    # string it matches carries neither `engine`/`tesseract`/`soffice`/
    # `libreoffice` (so `engine-gated` above cannot swallow it) nor
    # `PDF_TOOLING_SAMPLES_DIR` (so `samples-corpus-absent` cannot either), and
    # `tests/test_assert_skips.py` asserts BOTH directions rather than assuming
    # them -- the partition is the property, not the entry.
    #
    # VISIBILITY, NOT FAILURE. As the header above says, this census is
    # reporting only and neither exit-code rule changes. The *failing*
    # guarantee for that arm lives in whatever cadence runs it with
    # `PDF_TOOLING_PYPI_PROVENANCE=1`; conflating the two would claim a
    # strength this entry does not have.
    "provenance-endpoint-disabled": re.compile(
        r"provenance endpoint check disabled", re.IGNORECASE
    ),
    # PDF-91. `tests/test_website_contract.py`'s dist tier cannot run without a
    # built `website/dist/` (gitignored, not produced by `make ci` or `test`),
    # so outside `make website` those arms skip visibly by this named class
    # rather than vanishing into the unclassified remainder -- the identical
    # reasoning `PDF-30` and `PDF-47` recorded for their own classes above.
    #
    # APPENDED LAST, deliberately: first-match-wins, so this class can only
    # claim a skip no earlier class claimed. The reason string carries none of
    # `engine`/`tesseract`/`soffice`/`libreoffice`, `planning directory
    # absent`, `shallow clone`, `PDF_TOOLING_SAMPLES_DIR`, `parallel session`
    # or `provenance endpoint check disabled` -- verified against the live
    # registry above, not assumed -- so no earlier class can swallow it and it
    # can swallow none of theirs.
    #
    # VISIBILITY, NOT FAILURE, for this class specifically. Inside
    # `make website` the arms never reach this skip at all: `PDF_TOOLING_
    # WEBSITE_BUILT=1` turns the unbuilt-dist branch into a `pytest.fail`
    # instead (Design D4) -- a skip is not a pass, and the one job that exists
    # to run these arms must not be able to pass by skipping them.
    "website-not-built": re.compile(r"website not built", re.IGNORECASE),
    # PDF-140 D8. The full-scale render-memory arm (8 workers' worth of a
    # 1360-dpi A4 render) is opt-in via `PDF_TOOLING_FULL_SCALE_RSS=1`, so its
    # skip is a NAMED, COUNTED class (the PDF-47 precedent), not an anonymous
    # remainder. APPENDED LAST (first-match-wins); the reason string carries
    # none of the earlier classes' words, and `tests/test_assert_skips.py`
    # asserts the partition in both directions. VISIBILITY, NOT FAILURE.
    "full-scale-render-memory": re.compile(r"full-scale render memory", re.IGNORECASE),
}


def _skip_reason(case: ET.Element) -> str | None:
    """The reason text of *case*'s skip, or None if it is not a real skip.

    An `xfail` serializes as the same `<skipped>` element shape, and it is not a
    skip -- B-081, kept in one place so the census and the count cannot come to
    disagree about what they are counting.
    """
    skipped = case.find("skipped")
    if skipped is None or skipped.get("type") == "pytest.xfail":
        return None
    return f"{skipped.get('message', '')} {skipped.text or ''}"


def _skip_census(cases: list[ET.Element]) -> tuple[dict[str, int], int]:
    """How many skips fall in each named class, and how many in none.

    First match wins, so the classes stay a partition and a skip is never
    counted twice. `unclassified` is deliberately printed rather than dropped:
    a growing remainder is the thing this census exists to make visible.
    """
    census = dict.fromkeys(SKIP_CLASSES, 0)
    unclassified = 0
    for case in cases:
        reason = _skip_reason(case)
        if reason is None:
            continue
        for name, pattern in SKIP_CLASSES.items():
            if pattern.search(reason):
                census[name] += 1
                break
        else:
            unclassified += 1
    return census, unclassified


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Assert engine-gated SKIP visibility.")
    parser.add_argument("reports", type=Path, nargs="+", help="pytest JUnit XML report(s)")
    parser.add_argument(
        "--expect-zero",
        action="store_true",
        help=(
            "invert the assertion: FAIL if any engine-gated skip is present. "
            "Used by the engines-present job, where a skip means a test that "
            "should have exercised a real engine silently did not."
        ),
    )
    args = parser.parse_args(argv)

    cases: list[ET.Element] = []
    for report in args.reports:
        if not report.is_file():
            print(f"assert_skips: report not found: {report}", file=sys.stderr)
            return 2
        found = list(ET.parse(report).iter("testcase"))  # noqa: S314
        if not found:
            print(f"assert_skips: no test case in {report}", file=sys.stderr)
            return 2
        cases += found

    broken = [c for c in cases if c.find("failure") is not None or c.find("error") is not None]
    if broken:
        print(f"assert_skips: {len(broken)} test(s) FAILED or ERRORED:", file=sys.stderr)
        for case in broken:
            print(
                f"  - {case.get('classname')}::{case.get('name')}",
                file=sys.stderr,
            )
        return 1

    engine_skips = 0
    for case in cases:
        # B-081: an xfail is not a skip -- its reason text may still name an
        # engine, but that is not what this count is asking about. The
        # exclusion lives in `_skip_reason` so this count and the census below
        # cannot come to disagree about what a skip is.
        reason = _skip_reason(case)
        if reason is not None and ENGINE_REASON.search(reason):
            engine_skips += 1

    print(f"engine-gated skips: {engine_skips}")
    print(f"(scanned {len(cases)} testcases, 0 failures, 0 errors)")

    census, unclassified = _skip_census(cases)
    total_skips = sum(census.values()) + unclassified
    print(f"skips by class ({total_skips} total):")
    for name in SKIP_CLASSES:
        print(f"  {name}: {census[name]}")
    print(f"  unclassified: {unclassified}")

    if args.expect_zero:
        if engine_skips:
            print(
                f"assert_skips: {engine_skips} engine-gated skip(s) with engines INSTALLED — "
                "a test that should have exercised a real engine silently did not.",
                file=sys.stderr,
            )
            return 1
        return 0

    if engine_skips == 0:
        # PDF-06 makes this count non-vacuous: at least one engine-gated test
        # exists (`tests/test_testdata.py`, plus PDF-05's own arms in
        # `tests/test_doctor.py`), so a without-engines run reporting ZERO
        # engine-gated skips is a REGRESSION -- the harness stopped skipping
        # and started passing, or an engine-gated test was silently removed --
        # not the vacuity this script used to (correctly) report before PDF-06
        # landed. "Make the unverifiable case FAIL, not SKIP."
        print(
            "assert_skips: 0 engine-gated skips in a without-engines run. This count has been "
            "non-vacuous since PDF-06; a zero here means the harness stopped skipping visibly, "
            "or every engine-gated test was removed -- both are regressions.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
