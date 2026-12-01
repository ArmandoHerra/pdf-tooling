"""PDF-172's own arms for the serial timing tier (contract: tests/serial_tier.py).

Each arm reads one guarantee from the callee side: the pure helpers directly, the
Makefile through a real ``make -n`` expansion, and the registry through a real
collection in a subprocess.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Final

import pytest

from serial_tier import SERIAL_TIER, serial_session_exit, worker_refusal

REPO_ROOT: Final[Path] = Path(__file__).resolve().parent.parent
GATE_ARGS: Final[str] = "-W error -p no:cacheprovider"
SERIAL_STEP: Final[re.Pattern[str]] = re.compile(
    r"pytest [^|;]*-W error -p no:cacheprovider[^|;]*-m serial_timing -n 0"
)


def _make_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in {"MAKEFLAGS", "MAKELEVEL", "MFLAGS"}}


def _make(*args: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["make", *args],
        cwd=REPO_ROOT,
        env=_make_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def test_pdf172_a_worker_refuses_a_serial_tier_item() -> None:
    refusal = worker_refusal({"PYTEST_XDIST_WORKER": "gw3"})
    assert refusal is not None
    assert "reached an xdist worker (gw3)" in refusal
    assert "pytest -n 0" in refusal
    assert worker_refusal({}) is None


@pytest.mark.parametrize("target", ["test", "cover"])
def test_pdf172_make_test_and_cover_run_the_serial_step_after_the_parallel_pass(
    target: str,
) -> None:
    done = _make("-n", target, f"PYTEST_ARGS={GATE_ARGS}")
    assert done.returncode == 0
    expansion = done.stdout
    steps = list(re.finditer(r"uv run pytest[^|;]*", expansion))
    assert len(steps) == 2, [m.group(0) for m in steps]
    parallel, serial = steps
    assert "-m serial_timing" not in parallel.group(0)
    assert SERIAL_STEP.search(expansion[serial.start() - 5 :]) is not None
    assert parallel.start() < serial.start()
    if target == "cover":
        assert "--cov" in parallel.group(0)
        assert "--cov" not in serial.group(0)
    # Both steps' statuses reach `exit` through the rc chain.
    assert expansion.count("|| rc=$?") == 2
    assert re.search(r"exit \$rc\s*$", expansion) is not None


@pytest.mark.parametrize("flag", ["--junitxml", "--junit-xml"])
def test_pdf172_the_serial_step_writes_its_own_junit_and_refuses_the_spaced_form(
    flag: str,
) -> None:
    done = _make("-n", "test", f"PYTEST_ARGS={flag}=.scratch/j.xml")
    assert done.returncode == 0
    expansion = done.stdout
    assert expansion.count(f"{flag}=.scratch/j.xml") == 1
    assert expansion.count(f"{flag}=.scratch/j.serial.xml") == 1
    assert expansion.count(f"{flag}=.scratch/") == 2

    spaced = _make("test", "UV_RUN=echo PYTEST-WOULD-RUN", f"PYTEST_ARGS={flag} .scratch/j.xml")
    assert spaced.returncode == 2
    assert f"spell it {flag}=PATH.xml" in spaced.stderr or "spell it --junitxml=PATH.xml" in (
        spaced.stderr
    )
    assert "PYTEST-WOULD-RUN" not in spaced.stdout


@pytest.mark.parametrize(
    ("exitstatus", "markexpr", "testpaths", "keyword", "expected"),
    [
        (5, "serial_timing", False, "", 0),
        (5, "serial_timing", True, "nomatch", 0),
        (5, "serial_timing", True, "", 5),
        (5, "e2e", False, "", 5),
        (1, "serial_timing", False, "", 1),
        (0, "serial_timing", True, "", 0),
    ],
)
def test_pdf172_an_empty_serial_session_passes_only_when_the_caller_narrowed_it(
    exitstatus: int, markexpr: str, testpaths: bool, keyword: str, expected: int
) -> None:
    assert serial_session_exit(exitstatus, markexpr, testpaths, keyword) == expected


def _collected_members() -> tuple[set[str], str]:
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-m",
            "serial_timing",
            "-n",
            "0",
            "-p",
            "no:cacheprovider",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    ids = {line for line in done.stdout.splitlines() if "::" in line and not line.startswith(" ")}
    return ids, done.stdout


def test_pdf172_the_registry_equals_the_marked_items() -> None:
    collected, listing = _collected_members()
    assert collected, f"no serial_timing item collected (vacuous): {listing[-500:]}"
    registered = set(SERIAL_TIER)
    assert collected - registered == set(), (
        f"marked but not registered: {sorted(collected - registered)}"
    )
    assert registered - collected == set(), (
        f"registered but not marked: {sorted(registered - collected)}"
    )


def test_pdf172_no_serial_tier_member_is_engine_gated(pytestconfig: pytest.Config) -> None:
    # Collect the real items in a subprocess-free way: read the members' source marks.
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-m",
            "serial_timing and requires",
            "-n",
            "0",
            "-p",
            "no:cacheprovider",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    gated = [line for line in done.stdout.splitlines() if "::" in line]
    assert gated == [], f"engine-gated serial_timing member(s): {gated}"
    assert "no tests collected" in done.stdout or "deselected" in done.stdout, done.stdout[-300:]
