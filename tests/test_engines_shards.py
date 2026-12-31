"""PDF-189: the engines suite runs in shards, and `engines-present` judges them together.

The workflow arms read `ci.yml` with PyYAML. The behaviour arms use the real callees: the
step's own shell text, a real `make` with `UV_RUN` replaced by an echo, and real nested
pytest sessions for the shard filter and `scripts/combine_shards.py`.
"""

from __future__ import annotations

import ast
import math
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET  # noqa: N817
from collections import Counter
from pathlib import Path
from typing import Any, Final

import pytest
import yaml

from conftest import parse_shard, shard_of

REPO_ROOT: Final[Path] = Path(__file__).resolve().parent.parent
CI_WORKFLOW: Final[Path] = REPO_ROOT / ".github" / "workflows" / "ci.yml"
COMBINE: Final[Path] = REPO_ROOT / "scripts" / "combine_shards.py"
ASSERT_SKIPS: Final[Path] = REPO_ROOT / "scripts" / "assert_skips.py"
REPORT: Final[str] = "junit-engines-present.xml"
#: A fast module with tests in both shards; its tests import product code in-process.
SELECTION: Final[str] = "tests/unit/test_pages.py"


def _jobs() -> dict[str, Any]:
    return yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def _uses(job: dict[str, Any], action: str) -> dict[str, Any]:
    [step] = [s for s in job["steps"] if str(s.get("uses", "")).startswith(f"actions/{action}@")]
    return step


def _env(**extra: str) -> dict[str, str]:
    """This process's environment without make's or the outer coverage run's own settings."""
    dropped = ("MAKE", "MFLAGS", "COVER_", "COVERAGE_", "COV_CORE", "PYTEST_", "SERIAL_TIER_MODE")
    env = {k: v for k, v in os.environ.items() if not k.startswith((*dropped, "GITHUB_ACTIONS"))}
    return {**env, **extra}


#: Everything a step of either job may say. `if`, `continue-on-error` and `shell` are not here:
#: each could turn a red step, or a step that never ran, into a green job.
STEP_KEYS: Final[frozenset[str]] = frozenset({"name", "uses", "with", "env", "run"})


# ---- the workflow ------------------------------------------------------------


def test_the_suite_job_shards_are_numbered_from_one_and_named_by_the_matrix_total() -> None:
    suite = _jobs()["engines-suite"]
    shards = suite["strategy"]["matrix"]["shard"]
    assert suite["strategy"]["matrix"].keys() == {"shard"}
    assert shards == list(range(1, len(shards) + 1)) and len(shards) > 1, shards
    assert suite["strategy"]["fail-fast"] is False
    assert "if" not in suite and suite["name"] == "engines-suite"
    [run] = [s["run"] for s in suite["steps"] if "make cover" in s.get("run", "")]
    part = "${{ matrix.shard }}/${{ strategy.job-total }}"
    assert run == f'make cover COVER_SHARD="{part}" PYTEST_ARGS="--junitxml={REPORT}"'
    upload = _uses(suite, "upload-artifact")
    assert "if" not in upload, "a shard that failed must not upload"
    given = dict(upload["with"])
    assert given.pop("path").split() == [".coverage", REPORT]
    assert given == {
        "name": "engines-shard-${{ matrix.shard }}-of-${{ strategy.job-total }}",
        "include-hidden-files": True,
        "if-no-files-found": "error",
        "overwrite": True,
    }


def test_neither_job_can_pass_without_its_steps_passing() -> None:
    """An exact list, so a `continue-on-error` or `defaults` added at job level reds here too."""
    jobs = _jobs()
    shared = {"name", "timeout-minutes", "runs-on", "steps"}
    assert jobs["engines-suite"].keys() == shared | {"strategy", "env"}
    assert jobs["engines-suite"]["strategy"].keys() == {"fail-fast", "matrix"}
    assert jobs["engines-present"].keys() == shared | {"needs", "if"}
    for name in ("engines-suite", "engines-present"):
        assert [s for s in jobs[name]["steps"] if not s.keys() <= STEP_KEYS] == [], name


def test_the_verdict_job_always_runs_and_checks_the_shards_first() -> None:
    jobs = _jobs()
    verdict = jobs["engines-present"]
    assert verdict["needs"] == "engines-suite"
    assert verdict["if"] == "${{ always() }}", "a skipped required check counts as passed"
    first = verdict["steps"][0]
    assert first["env"] == {"SHARDS_RESULT": "${{ needs.engines-suite.result }}"}
    assert _uses(verdict, "download-artifact")["with"] == {
        "pattern": "engines-shard-*",
        "path": "shards",
    }
    assert verdict["steps"][-1]["run"] == "make shards-verdict"

    def python(job: str) -> str:
        [step] = [s for s in jobs[job]["steps"] if "setup-uv" in str(s.get("uses"))]
        return str(step["with"]["python-version"])

    assert python("engines-present") == python("engines-suite"), "coverage must read one grammar"


def test_the_engines_are_installed_by_exactly_one_job() -> None:
    installers = [
        name
        for name, job in _jobs().items()
        if any("apt-get install" in s.get("run", "") for s in job["steps"])
    ]
    assert installers == ["engines-suite"]


@pytest.mark.parametrize("result", ["success", "failure", "cancelled", "skipped", ""])
def test_the_verdict_job_passes_only_when_every_shard_succeeded(result: str) -> None:
    script = _jobs()["engines-present"]["steps"][0]["run"]
    done = subprocess.run(["bash", "-e", "-c", script], env=_env(SHARDS_RESULT=result), timeout=30)
    assert (done.returncode == 0) is (result == "success")


def _basis(label: str) -> dict[str, float]:
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    [line] = re.findall(rf"^    # {re.escape(label)}: (.+)$", text, re.MULTILINE)
    pairs = (token.split("=", 1) for token in line.split())
    return {key: float(value) for key, value in pairs if ".." not in value}


def test_the_two_bounds_follow_from_their_basis_lines() -> None:
    p = _basis("PDF-189 prediction")
    work = p["complete_s"] - p["outside_med_s"] - p["session_med_s"]
    shard = p["outside_p95_s"] + p["session_p95_s"] + p["share"] * work + p["fixture_s"]
    for job in ("engines-suite", "engines-present"):
        basis = _basis(f"PDF-185 basis ({job})")
        want = min(30, max(5, math.ceil(3 * basis["p95_s"] / 60)))
        assert _jobs()[job]["timeout-minutes"] == want, job
        assert basis["p95_s"] <= 20 * 60, f"{job}: predicted p95 is over 20 minutes"
    assert _basis("PDF-185 basis (engines-suite)")["p95_s"] == round(shard, 1)


# ---- the shard filter --------------------------------------------------------


def test_every_node_id_is_in_exactly_one_shard_and_the_answer_never_changes() -> None:
    ids = [f"tests/test_a.py::test_{n}[{n}]" for n in range(2000)]
    for total in (1, 2, 3, 5):
        counts = Counter(shard_of(i, total) for i in ids)
        assert set(counts) == set(range(1, total + 1))
        assert max(counts.values()) < 1.2 * len(ids) / total, counts
    # A literal, because a salted hash would differ between runners and lose tests.
    assert [shard_of(f"tests/test_a.py::test_{n}", 2) for n in range(8)] == [1, 2, 1, 2, 2, 1, 2, 1]


@pytest.mark.parametrize("text", ["0/2", "3/2", "1/0", "1", "1/2/3", "x/2", "", "01/2"])
def test_a_malformed_shard_is_refused(text: str) -> None:
    with pytest.raises(Exception, match="is not I/N"):
        parse_shard(text)


def test_no_test_reads_the_sharded_session_items() -> None:
    """In a shard `session.items` is a part; a census must read the stashed whole."""
    readers = [
        f"{path.relative_to(REPO_ROOT)}"
        for path in sorted((REPO_ROOT / "tests").rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Attribute)
        and node.attr == "items"
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "session"
    ]
    assert readers == []


# ---- the Makefile ------------------------------------------------------------


def _make(tmp_path: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    argv = ["make", "-s", "-C", str(tmp_path), "-f", str(REPO_ROOT / "Makefile"), *args]
    argv.append("UV_RUN=echo RUN")
    return subprocess.run(
        argv, env=_env(**env), capture_output=True, text=True, timeout=60, check=False
    )


def test_only_a_shard_on_actions_drops_the_floor(tmp_path: Path) -> None:
    ci = {"GITHUB_ACTIONS": "true", "SERIAL_TIER_MODE": "skip"}
    part = _make(tmp_path, "cover", "COVER_SHARD=1/2", **ci)
    assert part.returncode == 0, part.stderr
    shard = part.stdout.splitlines()[0]
    assert "--shard=1/2" in shard and "fail-under" not in shard, shard
    # An exported COVER_SHARD changes nothing, and COVER_FLOOR cannot be lowered.
    for args, env in (([], {"COVER_SHARD": "1/2"}), (["COVER_FLOOR=--cov-fail-under=1"], {})):
        whole = _make(tmp_path, "cover", *args, **env)
        assert whole.returncode == 0, whole.stderr
        first = whole.stdout.splitlines()[0]
        assert "--shard" not in first, first
        assert "--cov-fail-under=85" in first, first
    local = _make(tmp_path, "cover", "COVER_SHARD=1/2")
    assert local.returncode == 2 and "only on GitHub Actions" in local.stderr
    assert "RUN" not in local.stdout


def test_the_verdict_target_runs_the_three_judgements_with_the_one_floor(tmp_path: Path) -> None:
    for i in (1, 2):
        (tmp_path / "shards" / f"engines-shard-{i}-of-2").mkdir(parents=True)
        (tmp_path / "shards" / f"engines-shard-{i}-of-2" / REPORT).touch()
    lines = _make(tmp_path, "shards-verdict").stdout.splitlines()
    reports = " ".join(f"shards/engines-shard-{i}-of-2/{REPORT}" for i in (1, 2))
    assert lines == [
        "RUN python scripts/combine_shards.py shards",
        f"RUN python scripts/assert_skips.py {reports} --expect-zero",
        "RUN coverage report --show-missing --fail-under=85",
    ]


# ---- the verdict over real shards ---------------------------------------------


def _python(*argv: str, cwd: Path = REPO_ROOT, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *argv],
        cwd=cwd,
        env=_env(**env),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


@pytest.fixture(scope="module")
def real_shards(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Two real shards of SELECTION, laid out as download-artifact lays them out."""
    root = tmp_path_factory.mktemp("shards")
    for i in (1, 2):
        shard = root / f"engines-shard-{i}-of-2"
        shard.mkdir()
        argv = ["-m", "pytest", SELECTION, "-n", "0", "-q", "-p", "no:cacheprovider"]
        argv += ["--cov=pdf_tooling", "--cov-report=", f"--shard={i}/2"]
        done = _python(
            *argv, f"--junitxml={shard / REPORT}", COVERAGE_FILE=str(shard / ".coverage")
        )
        assert done.returncode == 0, done.stdout + done.stderr
    return root


def _lose_a_shard(root: Path) -> None:
    shutil.rmtree(root / "engines-shard-2-of-2")


def _lose_a_shard_the_way_the_action_does(root: Path) -> None:
    """When its pattern matches one artifact, download-artifact extracts it straight into `path`."""
    _lose_a_shard(root)
    for item in (root / "engines-shard-1-of-2").iterdir():
        item.rename(root / item.name)


def _lose_the_coverage(root: Path) -> None:
    (root / "engines-shard-2-of-2" / ".coverage").unlink()


def _lose_the_report(root: Path) -> None:
    (root / "engines-shard-2-of-2" / REPORT).unlink()


def _empty_the_report(root: Path) -> None:
    (root / "engines-shard-2-of-2" / REPORT).write_text("<testsuites><testsuite/></testsuites>")


def _drop_a_case(root: Path) -> None:
    report = root / "engines-shard-2-of-2" / REPORT
    tree = ET.parse(report)
    suite = tree.getroot().find("testsuite")
    assert suite is not None
    suite.remove(next(iter(suite.iter("testcase"))))
    tree.write(report)


def _skip_a_whole_module(root: Path) -> None:
    """The case pytest writes for `importorskip` at module level, in the report of every shard."""
    for report in root.glob(f"*/{REPORT}"):
        case = '<testcase classname="" name="tests.test_x"><skipped message="collection skipped"/>'
        report.write_text(
            report.read_text().replace("</testsuite>", f"{case}</testcase></testsuite>")
        )


def _run_a_shard_twice(root: Path) -> None:
    shutil.copy(root / "engines-shard-1-of-2" / REPORT, root / "engines-shard-2-of-2" / REPORT)


@pytest.mark.parametrize(
    ("plant", "said"),
    [
        (None, "each in exactly one of 2 shards"),
        (_lose_a_shard, "not every shard 1..N of one N"),
        (_lose_a_shard_the_way_the_action_does, "not every shard 1..N of one N"),
        (_lose_the_coverage, ".coverage is missing or measured no line"),
        (_lose_the_report, "is missing or has no test case"),
        (_empty_the_report, "is missing or has no test case"),
        (_drop_a_case, "collected but ran in no shard: 1 test(s)"),
        (_skip_a_whole_module, "the whole module tests.test_x was skipped while collecting"),
        (_run_a_shard_twice, "ran more than once, or not collected here"),
    ],
)
def test_the_combiner_passes_only_a_complete_run(
    real_shards: Path, tmp_path: Path, plant: Any, said: str
) -> None:
    root = tmp_path / "shards"
    shutil.copytree(real_shards, root)
    if plant is not None:
        plant(root)
    done = _python(str(COMBINE), str(root), SELECTION)
    assert said in done.stdout + done.stderr, done.stdout + done.stderr
    assert done.returncode == (0 if plant is None else 1)
    assert (root / "combined.coverage").exists() is (plant is None)


def test_the_floor_reads_every_shards_lines(real_shards: Path, tmp_path: Path) -> None:
    """The combined data holds each shard's lines, and the floor command can go red on it."""
    from coverage import CoverageData

    root = tmp_path / "shards"
    shutil.copytree(real_shards, root)
    assert _python(str(COMBINE), str(root), SELECTION).returncode == 0

    def lines(path: Path) -> set[tuple[str, int]]:
        data = CoverageData(str(path))
        data.read()
        return {(f, n) for f in data.measured_files() for n in data.lines(f) or ()}

    parts = [lines(root / f"engines-shard-{i}-of-2" / ".coverage") for i in (1, 2)]
    assert lines(root / "combined.coverage") == parts[0] | parts[1]
    report = ["-m", "coverage", "report", "--fail-under"]
    combined = str(root / "combined.coverage")
    assert _python(*report, "1", COVERAGE_FILE=combined).returncode == 0
    assert _python(*report, "99", COVERAGE_FILE=combined).returncode == 2


def test_one_engine_skip_or_one_empty_report_in_any_shard_reds_the_zero_check(
    tmp_path: Path,
) -> None:
    def report(name: str, body: str) -> str:
        path = tmp_path / name
        path.write_text(f"<testsuites><testsuite>{body}</testsuite></testsuites>")
        return str(path)

    clean = report("clean.xml", '<testcase classname="a" name="b"/>')
    skip = '<skipped type="pytest.skip" message="tesseract unavailable (port OcrEngine)"/>'
    skipped = report("skip.xml", f'<testcase classname="a" name="c">{skip}</testcase>')
    empty = report("empty.xml", "")
    missing = str(tmp_path / "missing.xml")
    for other, code in ((clean, 0), (skipped, 1), (empty, 2), (missing, 2)):
        for pair in ([clean, other], [other, clean]):
            assert _python(str(ASSERT_SKIPS), *pair, "--expect-zero").returncode == code, pair
