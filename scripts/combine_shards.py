#!/usr/bin/env python3
"""Prove the engines-suite shards ran the whole suite once, then combine their coverage (PDF-189).

Usage: combine_shards.py DIR [pytest selection ...]

DIR holds one directory per shard, `engines-shard-<I>-of-<N>`, each with the shard's
`.coverage` and `junit-engines-present.xml`. The coverage floor cannot see a lost shard, so
this compares what the reports say ran with a collection made here, in this process: every
collected test must appear exactly once across all reports. The serial timing tier is left
out, because its own job runs it.
"""

from __future__ import annotations

import contextlib
import io
import re
import sys
import xml.etree.ElementTree as ET  # noqa: N817
from collections import Counter
from pathlib import Path

import pytest
from _pytest.junitxml import bin_xml_escape, mangle_test_address
from coverage import Coverage, CoverageData

REPORT = "junit-engines-present.xml"
Case = tuple[str, str]


def case_of(nodeid: str) -> Case:
    """The (classname, name) pytest writes in a JUnit report for *nodeid*."""
    names = mangle_test_address(nodeid)
    return ".".join(names[:-1]), str(bin_xml_escape(names[-1]))


def shard_dirs(root: Path) -> tuple[list[Path], list[str]]:
    """The shard directories, and why they are not exactly 1..N of one N."""
    found: dict[tuple[int, int], Path] = {}
    for path in sorted(root.glob("*/")):
        name = re.fullmatch(r"engines-shard-(\d+)-of-(\d+)", path.name)
        if name:
            found[int(name[1]), int(name[2])] = path
    totals = {total for _, total in found}
    if len(totals) != 1 or {i for i, _ in found} != set(range(1, max(totals) + 1)):
        return [], [f"{root}: shards found {sorted(found)}, not every shard 1..N of one N"]
    return [found[key] for key in sorted(found)], []


def collect(selection: list[str]) -> Counter[Case]:
    class Recorder:
        cases: Counter[Case] = Counter()

        @pytest.hookimpl(trylast=True)
        def pytest_collection_modifyitems(self, items: list[pytest.Item]) -> None:
            self.cases = Counter(case_of(i.nodeid) for i in items)

    recorder = Recorder()
    argv = ["--collect-only", "-qq", "-p", "no:cacheprovider", "-m", "not serial_timing"]
    listing = io.StringIO()
    with contextlib.redirect_stdout(listing):
        code = pytest.main([*argv, *selection], plugins=[recorder])
    if code != 0:
        print(listing.getvalue()[-4000:], file=sys.stderr)
        raise SystemExit(f"combine_shards: collecting the suite failed (pytest exit {code})")
    return recorder.cases


def main(argv: list[str]) -> int:
    root, selection = Path(argv[0]), argv[1:]
    shards, problems = shard_dirs(root)
    ran: Counter[Case] = Counter()
    for shard in shards:
        report, data = shard / REPORT, shard / ".coverage"
        cases = list(ET.parse(report).iter("testcase")) if report.is_file() else []  # noqa: S314
        if not cases:
            problems.append(f"{shard.name}: {REPORT} is missing or has no test case")
        # pytest reports a module skipped while collecting as one case with no class name.
        problems += [
            f"{shard.name}: the whole module {c.get('name')} was skipped while collecting "
            "(importorskip or a module-level skip), so none of its tests was collected or ran; "
            "skip inside the tests instead"
            for c in cases
            if not c.get("classname")
        ]
        ran.update((c.get("classname", ""), c.get("name", "")) for c in cases)
        measured = CoverageData(str(data))
        if data.is_file():
            measured.read()
        lines = sum(len(measured.lines(name) or ()) for name in measured.measured_files())
        print(f"{shard.name}: {len(cases)} test cases, {lines} measured lines")
        if not lines:
            problems.append(f"{shard.name}: .coverage is missing or measured no line")
    if not problems:
        expected = collect(selection)
        for label, cases_ in (
            ("collected but ran in no shard", expected - ran),
            ("ran more than once, or not collected here", ran - expected),
        ):
            problems += [f"{label}: {n} test(s)" for n in [cases_.total()] if n]
            problems += [f"  {name}::{test}" for name, test in sorted(cases_)[:10]]
    if problems:
        print("combine_shards: FAILED", *problems, sep="\n  ", file=sys.stderr)
        return 1
    combined = Coverage(data_file=str(root / "combined.coverage"))
    combined.combine([str(shard / ".coverage") for shard in shards], strict=True, keep=True)
    combined.save()
    print(f"combine_shards: {ran.total()} tests, each in exactly one of {len(shards)} shards")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
