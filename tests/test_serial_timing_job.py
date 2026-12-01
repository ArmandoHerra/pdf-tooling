"""PDF-185's own arms: the `serial-timing` CI job, the suite jobs' skip, the Makefile's
`SERIAL_TIER_MODE`, and the bounds `ci.yml` derives for four of its jobs.

Each arm reads one guarantee from the callee side. `ci.yml` is read with
`yaml.safe_load`, never by grep. `make` is a real subprocess whose `UV_RUN` is overridden
to an `echo`, so the exact pytest argv each step would run is printed and no pytest ever
starts. The bound arms recompute each `timeout-minutes` from the basis line above it with
the rule block's own formula, so a bound nobody can re-derive is red by name.
"""

from __future__ import annotations

import math
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Final

import pytest
import yaml

from ceiling_register import ceiling

REPO_ROOT: Final[Path] = Path(__file__).resolve().parent.parent
CI_WORKFLOW: Final[Path] = REPO_ROOT / ".github" / "workflows" / "ci.yml"
MAKEFILE: Final[Path] = REPO_ROOT / "Makefile"

#: The cap, bound to a name that is not a `*_CEILING` (the ratchet register stays unmoved).
CAP_MINUTES: Final[int] = int(ceiling("test_gate_budget.py::TIMEOUT_CEILING"))  # type: ignore[call-overload]

STEP_TOKEN: Final[str] = "PYTEST-WOULD-RUN"
NOTICE_PREFIX: Final[str] = "::notice title=serial timing tier::"
SUITE_JOBS: Final[tuple[str, ...]] = ("test", "engines-present", "without-engines")
MAKE_STEP: Final[re.Pattern[str]] = re.compile(r"\bmake (?:test|cover)\b")
#: The environment variables the tier's mode depends on, scrubbed so CI's own do not leak in.
_SCRUBBED: Final[frozenset[str]] = frozenset(
    {"MAKEFLAGS", "MAKELEVEL", "MFLAGS", "SERIAL_TIER_MODE", "GITHUB_ACTIONS"}
)


def _jobs() -> dict[str, Any]:
    return yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def _legs(job: dict[str, Any]) -> int:
    """The product of a job's matrix list axes, or 1 with no matrix."""
    matrix = (job.get("strategy") or {}).get("matrix") or {}
    legs = 1
    for key, axis in matrix.items():
        if key not in {"include", "exclude"} and isinstance(axis, list):
            legs *= len(axis)
    return legs


def _run_steps(job: dict[str, Any]) -> list[str]:
    return [step["run"].strip() for step in job["steps"] if "run" in step]


# --------------------------------------------------------------------------- #
# AC1 / AC2 -- the job and the suite jobs' skip
# --------------------------------------------------------------------------- #


def test_pdf185_the_serial_timing_job_runs_only_the_tier_on_the_test_matrix() -> None:
    jobs = _jobs()
    assert "serial-timing" in jobs, f"ci.yml has no serial-timing job: {sorted(jobs)}"
    tier, suite = jobs["serial-timing"], jobs["test"]

    tier_matrix = tier["strategy"]["matrix"]
    suite_matrix = suite["strategy"]["matrix"]
    for axis in sorted(set(tier_matrix) | set(suite_matrix)):
        assert tier_matrix.get(axis) == suite_matrix.get(axis), (
            f"serial-timing's {axis!r} axis {tier_matrix.get(axis)} differs from test's "
            f"{suite_matrix.get(axis)}"
        )
    assert tier["strategy"]["fail-fast"] is False
    assert tier["runs-on"] == "${{ matrix.os }}"
    assert tier["env"]["SERIAL_TIER_MODE"] == "only", (
        f"SERIAL_TIER_MODE is {tier['env'].get('SERIAL_TIER_MODE')!r}, expected 'only'"
    )

    gating = [run for run in _run_steps(tier) if run != "uv sync --locked"]
    assert gating == ['make test PYTEST_ARGS="--junitxml=junit-serial-timing.xml"'], gating

    uploads = [
        step
        for step in tier["steps"]
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert len(uploads) == 1, uploads
    assert uploads[0]["if"] == "always()"
    assert uploads[0]["with"]["path"] == "junit-serial-timing.serial.xml"
    assert uploads[0]["with"]["if-no-files-found"] == "error"

    def _pick(job: dict[str, Any], action: str, key: str) -> Any:
        [step] = [s for s in job["steps"] if str(s.get("uses", "")).startswith(action)]
        return step["with"][key]

    for action, key in (("actions/checkout@", "fetch-depth"), ("astral-sh/setup-uv@", "version")):
        assert _pick(tier, action, key) == _pick(suite, action, key), (action, key)
    assert "if" not in tier, "serial-timing must be a required job, not an advisory one"


def test_pdf185_every_suite_job_skips_the_serial_step() -> None:
    jobs = _jobs()
    suite = {
        name
        for name, body in jobs.items()
        if name != "serial-timing" and any(MAKE_STEP.search(run) for run in _run_steps(body))
    }
    assert suite == set(SUITE_JOBS), sorted(suite)
    for name in sorted(suite):
        mode = (jobs[name].get("env") or {}).get("SERIAL_TIER_MODE")
        assert mode == "skip", (
            f"{name} runs make test/cover without SERIAL_TIER_MODE: skip ({mode!r})"
        )
    setters = sorted(n for n, body in jobs.items() if "SERIAL_TIER_MODE" in (body.get("env") or {}))
    assert setters == sorted([*SUITE_JOBS, "serial-timing"]), setters


# --------------------------------------------------------------------------- #
# AC3 / AC4 / AC5 -- the Makefile's modes, through a real make
# --------------------------------------------------------------------------- #


def _make_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _SCRUBBED}
    env.update(extra)
    return env


def _make(
    target: str, tmp_path: Path, extra_args: tuple[str, ...] = (), **env: str
) -> subprocess.CompletedProcess[str]:
    """Real `make`; `UV_RUN` is an echo so no pytest starts. `cover` runs from `tmp_path`
    so `.make-cover.lock` never touches the repo root (CI's outer `make cover` holds it)."""
    argv = ["make"]
    if target == "cover":
        argv += ["-C", str(tmp_path), "-f", str(MAKEFILE)]
    argv += [target, f"UV_RUN=echo {STEP_TOKEN}", *extra_args]
    return subprocess.run(
        argv,
        cwd=REPO_ROOT,
        env=_make_env(**env),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _step_lines(stdout: str) -> list[str]:
    return [line for line in stdout.splitlines() if line.startswith(STEP_TOKEN)]


def _notice_lines(stdout: str) -> list[str]:
    return [line for line in stdout.splitlines() if line.startswith(NOTICE_PREFIX)]


@pytest.mark.parametrize(
    ("target", "env", "steps", "notices"),
    [
        ("test", {}, 2, 0),
        ("test", {"SERIAL_TIER_MODE": "both"}, 2, 0),
        ("test", {"SERIAL_TIER_MODE": "skip", "GITHUB_ACTIONS": "true"}, 1, 1),
        ("test", {"SERIAL_TIER_MODE": "only"}, 1, 0),
        ("cover", {}, 2, 0),
        ("cover", {"SERIAL_TIER_MODE": "skip", "GITHUB_ACTIONS": "true"}, 1, 1),
    ],
    ids=["test-unset", "test-both", "test-skip", "test-only", "cover-unset", "cover-skip"],
)
def test_pdf185_each_mode_runs_exactly_its_steps(
    tmp_path: Path, target: str, env: dict[str, str], steps: int, notices: int
) -> None:
    done = _make(target, tmp_path, **env)
    assert done.returncode == 0
    step_lines = _step_lines(done.stdout)
    assert len(step_lines) == steps, step_lines
    assert len(_notice_lines(done.stdout)) == notices
    mode = env.get("SERIAL_TIER_MODE", "both")
    serial = [line for line in step_lines if "-m serial_timing -n 0" in line]
    if mode == "only":
        assert serial == step_lines
    elif mode == "skip":
        assert serial == []
    else:
        assert len(serial) == 1 and step_lines[-1] == serial[0], step_lines
    if target == "cover" and mode != "only":
        assert "--cov=pdf_tooling" in step_lines[0]
        assert all("--cov" not in line for line in serial)


@pytest.mark.parametrize(
    ("target", "env", "refusal"),
    [
        ("test", {"SERIAL_TIER_MODE": "skip"}, "honoured only on GitHub Actions"),
        ("test", {"SERIAL_TIER_MODE": "bogus"}, "must be both, skip or only"),
        ("cover", {"SERIAL_TIER_MODE": "only"}, "would skip the coverage run"),
    ],
    ids=["skip-off-actions", "bogus", "cover-only"],
)
def test_pdf185_the_mode_refusals_exit_2_and_run_nothing(
    tmp_path: Path, target: str, env: dict[str, str], refusal: str
) -> None:
    done = _make(target, tmp_path, **env)
    assert done.returncode == 2
    assert refusal in done.stderr
    assert _step_lines(done.stdout) == []
    assert not (tmp_path / ".make-cover.lock").exists()


def test_pdf185_the_gate_test_cmd_still_runs_both_steps(tmp_path: Path) -> None:
    done = _make("test", tmp_path, extra_args=("PYTEST_ARGS=-W error -p no:cacheprovider",))
    assert done.returncode == 0, done.stderr
    step_lines = _step_lines(done.stdout)
    assert len(step_lines) == 2, step_lines
    assert all("-W error -p no:cacheprovider" in line for line in step_lines)
    assert "-m serial_timing -n 0" in step_lines[1]


# --------------------------------------------------------------------------- #
# AC7 / AC15 -- every bound recomputes from its basis
# --------------------------------------------------------------------------- #

_BASIS_LINE: Final[re.Pattern[str]] = re.compile(r"PDF-185 basis \((?P<job>[a-z-]+)\): (?P<kv>.+)")
_SUITE_KEYS: Final[frozenset[str]] = frozenset({"n", "p95_s", "runs", "cap", "floor"})
_TIER_KEYS: Final[frozenset[str]] = frozenset(
    {"n", "setup_p95_s", "tier_s", "runs", "cap", "floor"}
)


def _site(text: str, job: str) -> tuple[int, list[str]] | None:
    """The job's `timeout-minutes` value and the three lines directly above it."""
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line == f"  {job}:"), None)
    if start is None:
        return None
    for index in range(start + 1, len(lines)):
        if re.match(r"^  \S", lines[index]):
            return None
        found = re.match(r"^    timeout-minutes:\s*(\d+)\s*$", lines[index])
        if found:
            return int(found.group(1)), lines[max(0, index - 3) : index]
    return None


def _basis(job: str, above: list[str]) -> tuple[dict[str, str] | None, str]:
    matches = [m for m in map(_BASIS_LINE.search, above) if m and m.group("job") == job]
    if len(matches) != 1:
        return (
            None,
            f"{job}: no PDF-185 basis line above its timeout-minutes (found {len(matches)})",
        )
    pairs = dict(part.split("=", 1) for part in matches[0].group("kv").split())
    return pairs, ""


def _expected(p95: float, floor: int, cap: int) -> tuple[int, int]:
    raw = math.ceil(3 * p95 / 60)
    return min(cap, max(floor if p95 < 100 else 0, raw)), raw


def recompute_problems(text: str, job: str, legs: int, *, tier: bool) -> list[str]:
    """Every way `job`'s `timeout-minutes` fails to follow from its basis line."""
    site = _site(text, job)
    if site is None:
        return [f"{job}: no timeout-minutes site"]
    value, above = site
    basis, problem = _basis(job, above)
    if basis is None:
        return [problem]
    keys = _TIER_KEYS if tier else _SUITE_KEYS
    if set(basis) != keys:
        return [f"{job}: basis keys {sorted(basis)} != {sorted(keys)}"]
    cap, floor, n = int(basis["cap"]), int(basis["floor"]), int(basis["n"])
    problems: list[str] = []
    if cap != CAP_MINUTES:
        problems.append(f"{job}: basis cap {cap} != the register's {CAP_MINUTES}")
    if n < 15 * legs:
        problems.append(f"{job}: n {n} < 15 x {legs} legs")
    p95 = (
        round(float(basis["setup_p95_s"]) + float(basis["tier_s"]), 1)
        if tier
        else float(basis["p95_s"])
    )
    if p95 >= 30 * 60:
        problems.append(
            f"{job}: p95 {p95}s >= 30 min -- the cap cannot hold the job; STOP (X-1408)"
        )
    bound, raw = _expected(p95, floor, cap)
    if value != bound:
        problems.append(
            f"{job}: timeout-minutes {value} != min({cap}, max({floor if p95 < 100 else 0}, "
            f"ceil(3*{p95}/60)={raw})) = {bound}"
        )
    return problems


def capped_problems(text: str, job: str, legs: int) -> list[str]:
    """Where the 3x rule exceeds the cap, the lines above must say so and give the margin."""
    site = _site(text, job)
    if site is None:
        return [f"{job}: no timeout-minutes site"]
    value, above = site
    basis, problem = _basis(job, above)
    if basis is None:
        return [problem]
    p95 = float(basis["p95_s"])
    cap = int(basis["cap"])
    raw = math.ceil(3 * p95 / 60)
    if raw <= cap:
        return []
    cited = f"CAPPED at {cap} (OR-107)"
    margin = f"effective margin {cap} min / p95 = {cap * 60 / p95:.2f}x"
    block = "\n".join(above)
    if cited not in block or margin not in block:
        return [
            f"{job}: cap binds (ceil(3*p95/60)={raw}) but the comment lacks "
            f"'{cited}' and '{margin}'"
        ]
    return []


@pytest.mark.parametrize("job", SUITE_JOBS)
def test_pdf185_each_suite_bound_recomputes_from_its_basis(job: str) -> None:
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    problems = recompute_problems(text, job, _legs(_jobs()[job]), tier=False)
    assert problems == [], problems


@pytest.mark.parametrize("job", SUITE_JOBS)
def test_pdf185_a_capped_bound_cites_or107_and_its_margin(job: str) -> None:
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    problems = capped_problems(text, job, _legs(_jobs()[job]))
    assert problems == [], problems


def test_pdf185_the_serial_timing_bound_recomputes_from_its_basis() -> None:
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    problems = recompute_problems(text, "serial-timing", _legs(_jobs()["serial-timing"]), tier=True)
    assert problems == [], problems
    assert _site(text, "serial-timing") is not None and _site(text, "serial-timing")[0] == 28  # type: ignore[index]


# Scratch strings are module literals, never read from `ci.yml`, so a break planted in
# `ci.yml` never reaches the plant arms below.
_TIER_SCRATCH: Final[str] = """\
  serial-timing:
    # PDF-185 bound: p95 555.6s over 15 green runs (A..B);
    # 3x p95 = 27.8 min, rounded up.
    # PDF-185 basis (serial-timing): n=120 setup_p95_s=23.0 tier_s=532.6 runs=A..B cap=30 floor=5
    timeout-minutes: 28
"""
_TEST_SCRATCH: Final[str] = """\
  test:
    # PDF-185 bound: p95 1469.0s over 15 green runs (A..B);
    # 3x p95 = 73.5 min, CAPPED at 30 (OR-107) -- cap binds; effective margin 30 min / p95 = 1.23x.
    # PDF-185 basis (test): n=120 p95_s=1469.0 runs=A..B cap=30 floor=5
    timeout-minutes: 30
"""
_WITHOUT_SCRATCH: Final[str] = """\
  without-engines:
    # PDF-185 bound: p95 1226.0s over 15 green runs (A..B);
    # 3x p95 = 61.3 min, CAPPED at 30 (OR-107) -- cap binds; effective margin 30 min / p95 = 1.47x.
    # PDF-185 basis (without-engines): n=15 p95_s=1226.0 runs=A..B cap=30 floor=5
    timeout-minutes: 30
"""


def test_pdf185_a_planted_bound_drift_reddens_by_name() -> None:
    assert recompute_problems(_TIER_SCRATCH, "serial-timing", 8, tier=True) == []
    planted = _TIER_SCRATCH.replace("timeout-minutes: 28", "timeout-minutes: 27")
    assert planted != _TIER_SCRATCH, "the plant did not apply"
    problems = recompute_problems(planted, "serial-timing", 8, tier=True)
    assert len(problems) == 1 and "serial-timing" in problems[0] and "27 != " in problems[0], (
        problems
    )


@pytest.mark.parametrize("case", ["bound-below-the-rule", "capped-citation-removed"])
def test_pdf185_a_planted_suite_bound_drift_reddens_by_name(case: str) -> None:
    assert recompute_problems(_TEST_SCRATCH, "test", 8, tier=False) == []
    assert capped_problems(_WITHOUT_SCRATCH, "without-engines", 1) == []
    if case == "bound-below-the-rule":
        planted = _TEST_SCRATCH.replace("timeout-minutes: 30", "timeout-minutes: 29")
        assert planted != _TEST_SCRATCH, "the plant did not apply"
        problems = recompute_problems(planted, "test", 8, tier=False)
        assert len(problems) == 1 and problems[0].startswith("test: ") and "29 != " in problems[0]
        assert problems[0].endswith("= 30"), problems
    else:
        planted = _WITHOUT_SCRATCH.replace("CAPPED at 30 (OR-107) -- cap binds; ", "rounded up. ")
        assert planted != _WITHOUT_SCRATCH, "the plant did not apply"
        problems = capped_problems(planted, "without-engines", 1)
        assert len(problems) == 1 and problems[0].startswith("without-engines: "), problems
        assert "CAPPED" in problems[0]
