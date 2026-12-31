"""PDF-29's own guards: the timing record schema, the single source of
parallelism, the `ci.yml` job bounds, and the documented-wall-clock-claim rule.

**The cycle rule, applied to every assertion in this file: a control that has
never been observed RED is not a control.** Each guard below therefore ships
with the red beside it -- a scratch copy with one defect planted, asserted to
turn that exact guard red and to name the offender. Nothing here asserts only a
green.

Why these five things live in one file. They are one defect wearing five hats:
**a number taken under conditions that were not recorded cannot justify a
decision.** A `make ci` trend built from six self-measured figures on six
unknown hosts; a 250 ms startup budget whose dispersion exceeded its headroom; a
CI job with no bound at all, which produces no number when it hangs; and a
documented wall-clock claim wrong by roughly 6x because prose is not executed.
Each is the same disease at a different scale.

This file is `PDF-29`'s alone. `tests/test_docs_antirot.py` has a single owner
(`PDF-30`) and is deliberately not widened here; if `PDF-30` later consolidates
the documented-claim guard, it should CONSUME this one rather than build a
second.
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Final, NamedTuple
from xml.etree import ElementTree

import pytest
import yaml

REPO_ROOT: Final[Path] = Path(__file__).resolve().parent.parent
SCRIPTS_DIR: Final[Path] = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:  # pragma: no cover - import plumbing
    sys.path.insert(0, str(SCRIPTS_DIR))

from measure_gate import RECORD_FIELDS, validate_record  # noqa: E402

from ceiling_register import ceiling  # noqa: E402

CI_WORKFLOW: Final[Path] = REPO_ROOT / ".github" / "workflows" / "ci.yml"
MAKEFILE: Final[Path] = REPO_ROOT / "Makefile"
PYPROJECT: Final[Path] = REPO_ROOT / "pyproject.toml"
TESTING_DOC: Final[Path] = REPO_ROOT / "TESTING.md"
CLI_SPINE: Final[Path] = REPO_ROOT / "tests" / "test_cli_spine.py"
IMPORT_BOUNDARIES: Final[Path] = REPO_ROOT / "tests" / "test_import_boundaries.py"
#: This file, for the controls that assert against the matcher's own source.
MODULE_PATH: Final[Path] = Path(__file__).resolve()
PERF_DIR: Final[Path] = REPO_ROOT / "perf"
TREND_FILE: Final[Path] = PERF_DIR / "gate-timings.jsonl"

#: `timeout-minutes` may never exceed this. Design §7.
TIMEOUT_CEILING: Final = ceiling("test_gate_budget.py::TIMEOUT_CEILING")

#: The fifteen jobs, re-derived from the mapping rather than asserted from
#: memory. PDF-34 D4/X-472 coordinate 1: `docs-gate` moved this 10 -> 11,
#: consumed at `test_ci_yml_parses_to_exactly_twelve_jobs` (renamed
#: accordingly) and at `test_every_timeout_is_preceded_by_its_derivation`
#: (one bound per job) -- both passed there because `docs-gate` landed with
#: its own p95-derived `timeout-minutes` and derivation comment in the same
#: commit (X-473), not deferred to a follow-up. PDF-91 moves it 11 -> 12 the
#: same way: `website` lands with its own p95-derived bound and derivation
#: comment in this same commit, and the reader below is renamed again
#: (`test_ci_yml_parses_to_exactly_twelve_jobs`). PDF-117 moves it 12 -> 13 the
#: same way: `startup-latency` lands with its own derived bound and derivation
#: comment in this same commit, and the reader is renamed
#: (`test_ci_yml_parses_to_exactly_thirteen_jobs`). PDF-185 moves it 13 -> 14 the same way:
#: `serial-timing` lands with its own derived bound and derivation comment in this same commit
#: (`test_ci_yml_parses_to_exactly_fourteen_jobs`). PDF-189 moves it 14 -> 15: `engines-suite`
#: runs the suite in shards and `engines-present` judges them, each with its own bound
#: (`test_ci_yml_parses_to_exactly_fifteen_jobs`).
EXPECTED_JOB_COUNT: Final = 15


# --------------------------------------------------------------------------- #
# Shared derivations
# --------------------------------------------------------------------------- #


def ci_jobs() -> dict[str, Any]:
    """`ci.yml`'s `jobs:` mapping, PARSED -- never a two-space key grep.

    C-6: the roadmap said eleven jobs four times and `X-160` corrected it to
    ten, but **the wrong instrument was never corrected**, so it is still
    reproducible. `test_the_naive_two_space_key_grep_is_the_wrong_instrument`
    below pins the discrepancy so the wrong instrument cannot be substituted
    for this one silently.
    """
    document = yaml.safe_load(CI_WORKFLOW.read_text())
    jobs = document["jobs"]
    assert isinstance(jobs, dict)
    return jobs


def naive_two_space_keys(text: str) -> list[str]:
    """The WRONG instrument, kept executable on purpose (see above)."""
    return re.findall(r"^  ([a-zA-Z][a-zA-Z0-9_-]*):\s*$", text, re.MULTILINE)


#: A pytest parallelism setting, wherever it might be written. `[ -n "$$x" ]`
#: is a shell string test and appears legitimately in the Makefile, so the
#: pattern requires an actual worker count after the flag.
PARALLELISM_SETTING: Final[re.Pattern[str]] = re.compile(
    r"(?<![\w-])(-n\s+(?:auto|logical|\d+)|--numprocesses(?:[= ]\S+)?)"
)

#: `timeout-minutes: N` preceded within three lines by a comment naming its p95
#: and its observation window. AC16 -- the value is not the deliverable, the
#: derivation is; a bound nobody can re-derive is a guess with a number on it.
DERIVATION_COMMENT: Final[re.Pattern[str]] = re.compile(
    r"p95\s+[\d.]+s\s+over\s+\d+\s+green\s+runs", re.IGNORECASE
)


def timeout_sites(text: str) -> list[tuple[int, int, list[str]]]:
    """(1-based line number, value, the three preceding lines) per bound."""
    lines = text.splitlines()
    sites: list[tuple[int, int, list[str]]] = []
    for index, line in enumerate(lines):
        match = re.match(r"^\s*timeout-minutes:\s*(\d+)\s*$", line)
        if match:
            sites.append((index + 1, int(match.group(1)), lines[max(0, index - 3) : index]))
    return sites


# --------------------------------------------------------------------------- #
# AC1 -- the record schema, and its red: every required field, removed in turn
# --------------------------------------------------------------------------- #


def a_valid_record() -> dict[str, Any]:
    return {
        "timestamp": "2026-09-03T01:09:34-0600",
        "commit": "0" * 40,
        "dirty": False,
        "target": "ci",
        "variant": "default",
        "interpreter": {"version": "3.12.13", "executable": "/x/.venv/bin/python3"},
        "binary": "/x/.venv/bin/pdftooling",
        "binary_arm": "venv-sibling",
        "cache_state": "warm",
        "engines": {"tesseract": "/usr/bin/tesseract", "soffice": "/usr/bin/soffice"},
        "tests_collected": 2605,
        "coverage_pct": 94.2,
        "cpu_count": 8,
        "loadavg_start": 1.15,
        "loadavg_peak": 7.9,
        "loadavg_end": 6.2,
        "foreign_processes": [],
        "quiet": True,
        "wall_clock_s": 291.4,
        "distribution": None,
    }


def test_the_reference_record_validates() -> None:
    """Non-vacuity. If the valid record did not validate, every red below would
    fire for the wrong reason and the schema would be untested in both
    directions."""
    assert validate_record(a_valid_record()) == []


@pytest.mark.parametrize("field", RECORD_FIELDS, ids=list(RECORD_FIELDS))
def test_a_record_missing_any_required_field_is_rejected_by_name(field: str) -> None:
    """AC1's RED, one planted defect per required field.

    Each field earns its place by being a way two timings stop being comparable
    -- `cache_state` is why 331.25 s and 492.20 s were never the same
    measurement, `engines` is why 860 s and 529 s were not either. A schema that
    accepted a record without one of them would be recording exactly the
    unusable numbers this spec exists to replace.
    """
    record = a_valid_record()
    del record[field]
    problems = validate_record(record)
    assert problems, f"a record with {field!r} removed was accepted"
    assert any(field in problem for problem in problems), (
        f"the rejection did not name the missing field {field!r}: {problems}"
    )


def test_every_recorded_trend_line_is_a_valid_record() -> None:
    """The file the protocol writes must itself satisfy the protocol."""
    if not TREND_FILE.exists():
        pytest.skip(f"no trend file at {TREND_FILE} yet")
    for number, line in enumerate(TREND_FILE.read_text().splitlines(), start=1):
        if not line.strip():
            continue
        record = json.loads(line)
        assert validate_record(record) == [], f"{TREND_FILE.name}:{number} is invalid"


def test_the_protocol_documents_the_quiet_rule() -> None:
    """`perf/README.md` is where a later reader learns that a `quiet: false`
    record is an observation and never a baseline. Without that sentence the
    JSONL is another incommensurable trend."""
    text = (PERF_DIR / "README.md").read_text()
    assert "quiet" in text
    assert "baseline" in text.lower()
    assert re.search(r"0\.25\s*\*\s*cpu_count", text), (
        "perf/README.md must state the quietness DEFINITION, not merely the word"
    )


# --------------------------------------------------------------------------- #
# AC6 -- the parallelism setting has exactly one source
# --------------------------------------------------------------------------- #


def test_the_parallelism_lever_is_declared_in_the_shared_option_layer() -> None:
    """`-n auto` is in `[tool.pytest.ini_options] addopts` and is therefore read
    by every invocation -- `make test`, `make cover`, `make test-e2e`,
    `make samples-gate`, `make engines-gate`, and all three CI pytest steps."""
    text = PYPROJECT.read_text()
    addopts = re.search(r"^addopts\s*=\s*\"([^\"]*)\"", text, re.MULTILINE)
    assert addopts is not None, "pyproject.toml declares no addopts"
    assert "-n auto" in addopts.group(1), (
        f"addopts is {addopts.group(1)!r}; the parallelism lever must live here and only here"
    )


#: PDF-172: the one Makefile line allowed to set parallelism (the serial tier's `-n 0`).
SANCTIONED_SERIAL_LINE: Final[str] = "SERIAL_TIER_ARGS := -m serial_timing -n 0"


def parallelism_offenders(text: str) -> list[tuple[int, str]]:
    """Every parallelism setting in *text* except ONE copy of the sanctioned serial line."""
    offenders: list[tuple[int, str]] = []
    admitted = False
    for number, line in enumerate(text.splitlines(), start=1):
        if not PARALLELISM_SETTING.search(line):
            continue
        if line.strip() == SANCTIONED_SERIAL_LINE and not admitted:
            admitted = True
            continue
        offenders.append((number, line.strip()))
    return offenders


@pytest.mark.parametrize("path", [MAKEFILE, CI_WORKFLOW], ids=lambda p: p.name)
def test_no_second_source_of_parallelism_exists(path: Path) -> None:
    """AC6. A per-site convention cannot be asserted single-source; a config key
    can, and this is the assertion that makes the placement decision real rather
    than a preference stated in a comment. PDF-172 sanctions exactly one line."""
    text = path.read_text()
    offenders = parallelism_offenders(text)
    assert offenders == [], (
        f"{path.name} sets pytest parallelism at {offenders}. It belongs in exactly one "
        "place, [tool.pytest.ini_options] addopts -- a second site is a silent local/CI "
        "divergence the moment the two disagree."
    )
    sanctioned = [line for line in text.splitlines() if line.strip() == SANCTIONED_SERIAL_LINE]
    expected = 1 if path == MAKEFILE else 0
    assert len(sanctioned) == expected, (
        f"{path.name} carries the sanctioned serial line {len(sanctioned)} time(s), "
        f"expected {expected}"
    )


def test_a_planted_second_source_reddens_the_single_source_check(tmp_path: Path) -> None:
    """AC6's RED. Plant `-n 1` on a Makefile pytest invocation; the guard must
    name the file and the line."""
    scratch = tmp_path / "Makefile"
    original = MAKEFILE.read_text()
    planted = original.replace(
        "rc=0; $(UV_RUN) pytest $(PYTEST_ARGS) || rc=$$?;",
        "rc=0; $(UV_RUN) pytest -n 1 $(PYTEST_ARGS) || rc=$$?;",
        1,
    )
    assert planted != original, "the plant did not apply -- the anchor moved"
    scratch.write_text(planted)

    offenders = [
        (number, line.strip())
        for number, line in enumerate(scratch.read_text().splitlines(), start=1)
        if PARALLELISM_SETTING.search(line)
    ]
    assert offenders, "the single-source check did not notice a planted `-n 1`"
    assert any("pytest" in line for _, line in offenders)


def _plant_serial_tier(original: str, label: str) -> str:
    if label == "n0-on-the-test-step":
        old = "rc=0; $(UV_RUN) pytest $(PYTEST_ARGS) || rc=$$?;"
        return original.replace(
            old, old.replace("pytest $(PYTEST_ARGS)", "pytest -n 0 $(PYTEST_ARGS)"), 1
        )
    if label == "sanctioned-line-rewritten-to-n2":
        return original.replace(
            SANCTIONED_SERIAL_LINE, "SERIAL_TIER_ARGS := -m serial_timing -n 2", 1
        )
    return original.replace(
        SANCTIONED_SERIAL_LINE, f"{SANCTIONED_SERIAL_LINE}\n{SANCTIONED_SERIAL_LINE}", 1
    )


@pytest.mark.parametrize(
    "label",
    ["n0-on-the-test-step", "sanctioned-line-rewritten-to-n2", "sanctioned-line-duplicated"],
)
def test_pdf172_only_the_serial_tier_line_may_set_parallelism(tmp_path: Path, label: str) -> None:
    """PDF-172 D2: the guard admits exactly one sanctioned line, once, verbatim."""
    original = MAKEFILE.read_text()
    assert parallelism_offenders(original) == []
    planted = _plant_serial_tier(original, label)
    assert planted != original, "the plant did not apply -- the anchor moved"
    scratch = tmp_path / "Makefile"
    scratch.write_text(planted)
    text = scratch.read_text()
    offenders = parallelism_offenders(text)
    copies = [line for line in text.splitlines() if line.strip() == SANCTIONED_SERIAL_LINE]
    assert offenders, f"{label}: the guard did not notice the planted parallelism"
    assert any("-n " in line for _, line in offenders)
    if label == "sanctioned-line-duplicated":
        assert len(copies) == 2


def test_the_shell_string_test_is_not_mistaken_for_a_worker_count() -> None:
    """The negative control. `[ -n "$holder" ]` appears legitimately in the
    Makefile's concurrency guard; a pattern that flagged it would be deleted the
    first time it fired, which is how a guard dies."""
    assert PARALLELISM_SETTING.search('if [ -n "$$holder" ] && ! kill -0 "$$holder"') is None
    assert PARALLELISM_SETTING.search("uv run pytest -n auto") is not None
    assert PARALLELISM_SETTING.search("pytest --numprocesses=4") is not None


# --------------------------------------------------------------------------- #
# AC15 / AC16 -- every job bounded, every bound derived
# --------------------------------------------------------------------------- #


def test_ci_yml_parses_to_exactly_fifteen_jobs() -> None:
    jobs = ci_jobs()
    assert len(jobs) == EXPECTED_JOB_COUNT, sorted(jobs)


def test_every_ci_job_carries_an_integer_timeout_minutes() -> None:
    """AC15. Without this, a `main`-push run -- which `cancel-in-progress:
    false` deliberately never cancels -- has NO bound but GitHub's 360-minute
    default, and a hung leg produces no number at all."""
    unbounded = sorted(
        name for name, body in ci_jobs().items() if not isinstance(body.get("timeout-minutes"), int)
    )
    assert unbounded == [], f"jobs with no integer timeout-minutes: {unbounded}"


def test_deleting_one_jobs_timeout_reddens_the_check_by_name(tmp_path: Path) -> None:
    """AC15's RED, on a scratch copy: strip `secret-scan`'s bound and the parse
    must name that job and no other."""
    scratch = tmp_path / "ci.yml"
    lines = CI_WORKFLOW.read_text().splitlines(keepends=True)
    inside_secret_scan = False
    kept: list[str] = []
    for line in lines:
        if re.match(r"^  [a-zA-Z][a-zA-Z0-9_-]*:\s*$", line):
            inside_secret_scan = line.strip() == "secret-scan:"
        if inside_secret_scan and re.match(r"^\s*timeout-minutes:\s*\d+\s*$", line):
            continue
        kept.append(line)
    scratch.write_text("".join(kept))

    jobs = yaml.safe_load(scratch.read_text())["jobs"]
    unbounded = sorted(
        name for name, body in jobs.items() if not isinstance(body.get("timeout-minutes"), int)
    )
    assert unbounded == ["secret-scan"], (
        f"the parse should have named exactly the stripped job; got {unbounded}"
    )


def test_the_naive_two_space_key_grep_is_the_wrong_instrument() -> None:
    """AC15's SECOND red -- against the instrument rather than the workflow.

    `X-160` corrected the job count from eleven to ten but not the instrument
    that produced eleven, so the wrong instrument is still reproducible. It is
    pinned here so it cannot be substituted for the parse silently.

    MEASURED AT THIS COMMIT the naive regex returns **14**, not the 11 the
    correction record quotes -- the four extras are the `on:` trigger keys
    (`push`, `pull_request`, `workflow_dispatch`, `workflow_call`), and the
    figure in the record predates `workflow_dispatch`/`workflow_call` being
    added. The exact number is not the point and is not asserted; the point is
    that the two instruments DISAGREE, and by exactly the trigger keys.
    """
    text = CI_WORKFLOW.read_text()
    naive = naive_two_space_keys(text)
    parsed = sorted(ci_jobs())
    assert len(naive) > len(parsed), (
        "the naive grep no longer over-counts, so this control has stopped controlling -- "
        "re-derive it before deleting it"
    )
    extras = sorted(set(naive) - set(parsed))
    triggers = sorted(yaml.safe_load(text)["on"])
    assert extras == triggers, (
        f"the naive grep's over-count is {extras}, which is not the `on:` trigger set "
        f"{triggers} -- the over-count now has a second cause worth understanding"
    )


def test_no_timeout_exceeds_the_ceiling() -> None:
    """`.get()` rather than `[...]` on purpose: observed RED once with a job's
    key deleted, this raised KeyError instead of reporting. A control that
    ERRORS where it should report is one a reader will disable rather than
    read, and the missing-key case is the neighbouring test's to name."""
    over = {
        name: body.get("timeout-minutes")
        for name, body in ci_jobs().items()
        if isinstance(body.get("timeout-minutes"), int)
        and body["timeout-minutes"] > TIMEOUT_CEILING
    }
    assert over == {}, f"bounds over the {TIMEOUT_CEILING}-minute ceiling: {over}"


def test_every_timeout_is_preceded_by_its_derivation() -> None:
    """AC16. The value is not the deliverable; the derivation is. A later reader
    must be able to tell a bound derived from p95 over a stated window from a
    number somebody liked."""
    sites = timeout_sites(CI_WORKFLOW.read_text())
    assert len(sites) == EXPECTED_JOB_COUNT, f"expected one bound per job, found {len(sites)}"
    undocumented = [
        (line_number, value)
        for line_number, value, preceding in sites
        if not any(DERIVATION_COMMENT.search(line) for line in preceding)
    ]
    assert undocumented == [], (
        f"timeout-minutes with no derivation comment within three lines: {undocumented}"
    )


def test_stripping_one_derivation_comment_reddens_the_check(tmp_path: Path) -> None:
    """AC16's RED."""
    scratch = tmp_path / "ci.yml"
    text = CI_WORKFLOW.read_text()
    stripped = re.sub(
        r"^    # PDF-29 bound: p95 14\.0s.*\n    # 3x p95.*\n",
        "",
        text,
        count=1,
        flags=re.MULTILINE,
    )
    assert stripped != text, "the plant did not apply -- lint's comment moved"
    scratch.write_text(stripped)

    undocumented = [
        (line_number, value)
        for line_number, value, preceding in timeout_sites(scratch.read_text())
        if not any(DERIVATION_COMMENT.search(line) for line in preceding)
    ]
    assert len(undocumented) == 1, (
        f"stripping one derivation comment should leave exactly one bound undocumented; "
        f"got {undocumented}"
    )


# --------------------------------------------------------------------------- #
# AC11 -- STARTUP_BUDGET_MS may not move without its measurement beside it
# --------------------------------------------------------------------------- #

#: The five figures a distribution must carry, plus the STATISTIC that says what
#: they are figures OF. The last one is not pedantry: a *median under
#: contention* and a *fastest-of-5 at low load* are different statistics of the
#: same distribution and differ by tens of milliseconds, and quoting either as
#: "headroom" without naming which produced two irreconcilable headroom figures
#: on this very row (4.7 ms and ~29 ms).
EVIDENCE_TOKENS: Final = ("STATISTIC", "DATE", "COMMIT", "HOST", "INTERPRETER", "ENGINES")
DISTRIBUTION_TOKENS: Final = ("min", "median", "p95", "max", "spread")


def budget_block(text: str) -> tuple[float, str]:
    """(the constant, the comment block immediately above it)."""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        match = re.match(r"^STARTUP_BUDGET_MS\s*=\s*([\d.]+)\s*$", line)
        if not match:
            continue
        start = index
        while start > 0 and lines[start - 1].startswith("#"):
            start -= 1
        return float(match.group(1)), "\n".join(lines[start:index])
    raise AssertionError("STARTUP_BUDGET_MS is not defined in tests/test_cli_spine.py")


def test_a_moved_startup_budget_carries_its_measurement() -> None:
    """AC11. Raising the constant without the adjacent measurement is
    mechanically forbidden -- the three sentinel medians on record (224.7 ->
    242.7 -> 243.2) trend upward across the same instrument while verbs were
    added, so a widening that silences a genuine startup regression is a live
    risk and not a hypothetical one."""
    value, block = budget_block(CLI_SPINE.read_text())
    if value == 250.0:
        return
    missing = [token for token in EVIDENCE_TOKENS if token not in block]
    assert missing == [], f"STARTUP_BUDGET_MS = {value} but its block omits {missing}"
    absent = [token for token in DISTRIBUTION_TOKENS if token not in block]
    assert absent == [], f"STARTUP_BUDGET_MS = {value} but its block omits {absent}"


def test_a_raised_constant_with_no_evidence_block_reddens(tmp_path: Path) -> None:
    """AC11's RED: the same check against a planted bare constant."""
    scratch = tmp_path / "planted.py"
    scratch.write_text("# unrelated comment\nSTARTUP_BUDGET_MS = 400.0\n")
    value, block = budget_block(scratch.read_text())
    assert value == 400.0
    missing = [token for token in EVIDENCE_TOKENS if token not in block]
    assert missing, "a bare raised constant was accepted -- the guard is not checking the block"


# --------------------------------------------------------------------------- #
# The load-immune companion, and the ONE proposition it may abstain on
#
# WHY THIS IS AN AST WALK AND NOT A GREP, and it is the same lesson twice.
# The first version of this guard asserted `"getloadavg" not in body`. An
# independent verifier defeated it in one line, with the mechanism shipped ten
# lines away in this very cycle: it planted
# `if os.environ.get("PYTEST_XDIST_WORKER"): pytest.skip(...)` -- the abstention
# `tests/test_cli_spine.py::test_help_stays_within_the_startup_budget` itself
# uses -- into Section 6's bodies. The guard passed (1 passed, noticed nothing)
# while Section 6 reported `3 skipped` on every worker. **The startup claim was
# then held by two tests that both skip, i.e. by nothing, and this file said it
# was fine.**
#
# That is `B-106`'s lesson one step along, and `AC20` in this same file already
# applies it to prose: an exact-phrase guard *answers "is this STRING gone", not
# "is this CLAIM gone"*. A guard naming `getloadavg` AND `PYTEST_XDIST_WORKER`
# would be the same defect a third step along -- the next mechanism has a
# different name too. So the proposition is stated positively and the SHAPE is
# what is matched:
#
#   **Section 6 may abstain on exactly one thing: the build under test is not
#   there to measure. Every other abstention, by any mechanism, is a red.**
#
# Sanctioned is decided by the guarding CONDITION, not by the function's name.
# Keying on names is how a bypass gets written inside an already-allowlisted
# function; keying on the condition means an xdist skip planted into the
# sanctioned fixture itself still reddens.
#
# Scope is deliberately OVER-approximated: every function defined inside
# Section 6's span, plus every module-level function anywhere in that file that
# Section 6 transitively calls. A precise call graph is one missed edge (an
# autouse fixture, a `getattr` dispatch) away from a false negative, and the
# cost of the over-approximation is only that nobody may write abstention code
# in Section 6 at all -- which is the rule being enforced.
# --------------------------------------------------------------------------- #

SECTION_SIX_BANNER: Final = "Section 6 -- what `pdftooling --help` IMPORTS"

#: Section 6's three claim-bearing assertions, kept as an explicit FLOOR.
#:
#: **This is no longer the roster.** `section_six_test_names()` DERIVES that
#: from the section span, and the derivation is `PDF-42`'s repair of `E6`: this
#: hand-typed tuple said **3**, the roadmap item said **5**, and the file
#: contained **6**. None of the three was derived, so the disagreement was
#: invisible. A transcribed roster cannot notice a member it never listed, and
#: -- `d933b5abdd`, one level in -- it equally cannot notice a member that
#: stopped being COLLECTED while its `def` stayed in the text.
#: PDF-55 D4/AC14 adds `test_the_product_import_ratio_stays_under_its_ceiling`,
#: the new claim-bearing arm that replaces
#: `test_total_import_self_time_stays_under_the_ceiling` (retired, D5/AC12).
SECTION_SIX_CLAIM_BEARING: Final = (
    "test_help_imports_no_third_party_package_outside_the_pin",
    "test_help_import_count_stays_under_the_ceiling",
    "test_the_help_import_census_is_not_vacuous",
    "test_the_product_import_ratio_stays_under_its_ceiling",
    # PDF-68 D7/AC14: the arm that holds TOTAL startup import cost -- the
    # proposition no default-running arm held after PDF-55 retired
    # `TOTAL_IMPORT_US_CEILING`. It is a FLOOR member here, not the roster:
    # the roster is derived (`section_six_test_names`), and this tuple only
    # pins the members whose removal must never read as a refactor.
    "test_total_startup_import_cost_stays_under_its_ceiling",
)

#: The ONLY admissible precondition: the venv's console script is not there, so
#: there is no build to census (`PLAN.md` §10.1 rule 5 -- absent precondition,
#: skip with a reason, never pass). Matched against the guarding condition's
#: source, so it survives `if not X.exists()`, `if not X.is_file()`, and a
#: `skipif` decorator carrying the same test.
SANCTIONED_CONDITION: Final[re.Pattern[str]] = re.compile(
    r"VENV_CONSOLE_SCRIPT\b[^\n]*\.(exists|is_file)\(\)"
)

#: Abstention by call. `fail` is deliberately absent -- failing is the opposite
#: of abstaining and is what this section is FOR.
ABSTAINING_CALLS: Final = frozenset({"skip", "xfail", "importorskip", "exit"})

#: Abstention by decorator, matched on the dotted tail so `pytest.mark.skipif`,
#: `mark.skipif` and a bare `skipif` all count.
ABSTAINING_DECORATORS: Final = frozenset({"skip", "skipif", "xfail"})

#: Abstention by exception.
ABSTAINING_EXCEPTIONS: Final = frozenset({"SkipTest", "Skipped"})

#: Sensing host load or worker identity AT ALL. Separate from the abstention
#: rule on purpose: `modules = [] if os.getloadavg()[0] > 4 else census()` is
#: not a skip, does not fail, and empties the census -- an abstention that
#: reports itself as a pass. Identifiers only; comments and docstrings are
#: exempt by construction because this reads the AST.
LOAD_SENSING_NAMES: Final = frozenset(
    {"getloadavg", "loadavg", "cpu_count", "sched_getaffinity", "getaffinity", "psutil"}
)
#: The same proposition where it hides in a STRING: a key or token naming
#: worker identity or host load.
#:
#: **This was three exact literals and `b5d1027aa1` was filed against it.**
#: pytest-xdist sets `PYTEST_XDIST_TESTRUNUID` on EVERY worker, and that key
#: contains none of `PYTEST_XDIST_WORKER`, `XDIST_WORKER` or `loadavg` as a
#: substring -- so a census narrowed on it sailed through. The header above
#: already argued its way to the right principle for the AST-identifier arm
#: (`LOAD_SENSING_NAMES`): *the next mechanism has a different name too, so the
#: proposition is stated positively and the SHAPE is what is matched.* The
#: string arm simply never received that reasoning. It does now.
#:
#: A fourth literal would be the same defect with a longer list. Each
#: alternative below names a SHAPE, and `test_the_load_sensing_matcher_is_a_-
#: proposition_not_a_list` pins that it catches a plausible sibling nobody has
#: filed yet -- a pattern tuned to exactly the known cases is the same defect in
#: regex clothing.
LOAD_SENSING_LITERAL_PATTERN: Final[re.Pattern[str]] = re.compile(
    "|".join(
        (
            r"XDIST",  # PYTEST_XDIST_WORKER / _TESTRUNUID / _WORKER_COUNT / _AUTO_NUM_WORKERS
            r"LOADAVG",  # `os.getloadavg` spelled as a string rather than called
            r"NUMPROCESSES",  # pytest-xdist's own --numprocesses, and its env spellings
            r"WORKERINPUT",  # xdist's `config.workerinput` (and the legacy `slaveinput`)
            r"EXECNET",  # xdist's transport -- the next name for the same idea
            r"\bgw\d+\b",  # the worker ID VALUE, for a census keyed on it directly
        )
    ),
    re.IGNORECASE,
)


class Abstention(NamedTuple):
    """One way out of running, found in Section 6."""

    function: str
    mechanism: str
    lineno: int
    condition: str

    @property
    def sanctioned(self) -> bool:
        return bool(SANCTIONED_CONDITION.search(self.condition))

    def __str__(self) -> str:  # pragma: no cover - failure-message plumbing
        where = self.condition or "<unconditional>"
        return f"{self.function}:{self.lineno} abstains via {self.mechanism} on `{where}`"


def _dotted(node: ast.AST) -> str:
    """`pytest.mark.skipif` from the Attribute/Name chain, or ''."""
    parts: list[str] = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
    return ".".join(reversed(parts))


def section_span(text: str, banner: str) -> tuple[int, int]:
    """1-based [start, end) line range of the banner-named section.

    The end is the next section banner, so this keeps working when `PDF-30`
    appends Section 7 -- the file is append-only and its section numbers are
    taken by re-reading it, never from a spec.
    """
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if banner in line), None)
    assert start is not None, (
        f"{banner!r} is gone from {IMPORT_BOUNDARIES.name}; the contention-immune companion "
        "no longer exists and the startup claim is held by a test that skips under `-n auto`, "
        "i.e. by nothing"
    )
    for index in range(start + 1, len(lines)):
        if re.match(r"^#\s*Section \d+ --", lines[index]):
            return start + 1, index + 1
    return start + 1, len(lines) + 1


def _abstentions_in(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[Abstention]:
    found: list[Abstention] = []
    is_test = function.name.startswith("test_")

    for decorator in function.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        dotted = _dotted(target)
        if dotted.split(".")[-1] in ABSTAINING_DECORATORS:
            condition = ""
            if isinstance(decorator, ast.Call) and decorator.args:
                condition = ast.unparse(decorator.args[0])
            found.append(Abstention(function.name, f"@{dotted}", decorator.lineno, condition))

    def visit(node: ast.AST, guards: tuple[str, ...]) -> None:
        """Check *node* itself, THEN descend -- an early `return` IS the
        statement in an `if` body, so a child-only walk never sees it. (It did
        not: this walk's own fourth red control caught the omission.)"""
        if isinstance(node, ast.If):
            condition = ast.unparse(node.test)
            visit(node.test, guards)
            for statement in node.body:
                visit(statement, (*guards, condition))
            for statement in node.orelse:
                visit(statement, (*guards, f"not ({condition})"))
            return
        if isinstance(node, ast.Call):
            dotted = _dotted(node.func)
            tail = dotted.split(".")[-1]
            # `pytest.skip` and a bare `skip` imported from pytest both count;
            # `sys.exit` and `os._exit` do not -- they are not abstentions,
            # they are the harness dying.
            if tail in ABSTAINING_CALLS and (dotted == tail or "pytest" in dotted):
                found.append(Abstention(function.name, dotted, node.lineno, " and ".join(guards)))
        if isinstance(node, ast.Raise) and node.exc is not None:
            raised = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
            if _dotted(raised).split(".")[-1] in ABSTAINING_EXCEPTIONS:
                found.append(
                    Abstention(
                        function.name,
                        f"raise {_dotted(raised)}",
                        node.lineno,
                        " and ".join(guards),
                    )
                )
        if isinstance(node, ast.Return) and is_test and guards:
            found.append(
                Abstention(function.name, "conditional return", node.lineno, " and ".join(guards))
            )
        for child in ast.iter_child_nodes(node):
            visit(child, guards)

    for statement in function.body:
        visit(statement, ())
    return found


def _called_names(node: ast.AST) -> set[str]:
    names = {
        _dotted(child.func).split(".")[0]
        for child in ast.walk(node)
        if isinstance(child, ast.Call) and _dotted(child.func)
    }
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        names |= {argument.arg for argument in node.args.args}  # fixtures, by name
    return names


def section_six_functions(text: str) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """Every function defined in Section 6, plus every module-level function in
    the file it transitively reaches (a helper planted three sections up and
    called from here abstains just as effectively)."""
    tree = ast.parse(text)
    start, end = section_span(text, SECTION_SIX_BANNER)
    module_functions = {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    selected = {name: node for name, node in module_functions.items() if start <= node.lineno < end}
    frontier = list(selected.values())
    while frontier:
        for name in _called_names(frontier.pop()):
            if name in module_functions and name not in selected:
                selected[name] = module_functions[name]
                frontier.append(module_functions[name])
    return list(selected.values())


def section_six_test_names(text: str) -> list[str]:
    """Every `test_*` DEFINED inside Section 6's span, DERIVED by parsing it.

    `section_span()` already survives an appended Section 7, so this grows with
    the file. That is the whole content of `D5`: a test added to Section 6
    tomorrow is covered by the execution receipt with **zero author action**,
    and the three-way count disagreement `E6` recorded stops being a thing that
    can happen rather than being corrected once and drifting again.

    This is the same `discover_verbs()` contract `tests/registry.py` already
    relies on, applied to a roster that was being retyped by hand.
    """
    tree = ast.parse(text)
    start, end = section_span(text, SECTION_SIX_BANNER)
    return sorted(
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and start <= node.lineno < end
        and node.name.startswith("test_")
    )


def section_six_abstentions(text: str) -> list[Abstention]:
    """Every way out of running that Section 6 can reach, by any mechanism."""
    found: list[Abstention] = []
    for function in section_six_functions(text):
        found.extend(_abstentions_in(function))
    # Module scope too: `pytest.skip(..., allow_module_level=True)` inside the
    # section would silence every test in the FILE, not merely this section.
    tree = ast.parse(text)
    start, end = section_span(text, SECTION_SIX_BANNER)
    loose = [
        node
        for node in tree.body
        if start <= node.lineno < end
        and not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
    ]
    if loose:
        holder = ast.parse("def _module_scope() -> None:\n    pass\n").body[0]
        assert isinstance(holder, ast.FunctionDef)  # narrowing, for mypy
        holder.name = "<module scope>"
        holder.body = loose
        found.extend(_abstentions_in(holder))
    return sorted(found, key=lambda item: item.lineno)


def section_six_load_sensing(text: str) -> list[str]:
    """Identifiers and env-var literals in Section 6's CODE (never its prose)
    that sense host load or worker identity."""
    offenders: list[str] = []
    docstrings: set[int] = set()
    for function in section_six_functions(text):
        for node in ast.walk(function):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                first = node.body[0] if node.body else None
                if (
                    isinstance(first, ast.Expr)
                    and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)
                ):
                    docstrings.add(id(first.value))
        for node in ast.walk(function):
            if isinstance(node, ast.Attribute) and node.attr in LOAD_SENSING_NAMES:
                offenders.append(f"{function.name}:{node.lineno} {_dotted(node)}")
            elif isinstance(node, ast.Name) and node.id in LOAD_SENSING_NAMES:
                offenders.append(f"{function.name}:{node.lineno} {node.id}")
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docstrings
                and LOAD_SENSING_LITERAL_PATTERN.search(node.value) is not None
            ):
                offenders.append(f"{function.name}:{node.lineno} {node.value!r}")
    return offenders


def test_the_load_immune_companion_exists_and_cannot_abstain() -> None:
    """The other half of Design §6, and the reason the wall-clock test's
    abstention is honest rather than a quiet retreat.

    Under `-n auto` the wall-clock startup test SKIPS on every worker, so it
    does not run on any `test` or engine leg; it runs, serially, in exactly one
    advisory job, `startup-latency` (PDF-117). That is only tolerable because a control that
    CANNOT abstain replaced it. Nobody gets to `fix` a flake by teaching the
    replacement to skip too -- by ANY mechanism, which is the correction this
    guard carries after an independent verifier walked through the first
    version of it using the xdist skip shipped ten lines away.
    """
    text = IMPORT_BOUNDARIES.read_text()
    section_span(text, SECTION_SIX_BANNER)  # asserts the section still exists

    derived = section_six_test_names(text)
    assert derived, (
        "the derived Section 6 roster is EMPTY. Either the section lost every test or the "
        "derivation broke; both are the same outcome for this guard, which would otherwise "
        "go on reporting green over a section that guards nothing."
    )
    for name in SECTION_SIX_CLAIM_BEARING:
        assert f"def {name}" in text, f"Section 6 lost {name}"
    missing = [name for name in SECTION_SIX_CLAIM_BEARING if name not in derived]
    assert missing == [], (
        f"a claim-bearing test is no longer DEFINED inside Section 6's span: {missing}. "
        f"Derived roster: {derived}. Moving one out of the section takes it out of this "
        "guard's reach without deleting it, which reads as a refactor in review."
    )

    unsanctioned = [item for item in section_six_abstentions(text) if not item.sanctioned]
    assert unsanctioned == [], (
        "Section 6 has grown an abstention that is not the build-absent precondition:\n  "
        + "\n  ".join(str(item) for item in unsanctioned)
        + "\nIts whole point is being load-IMMUNE. If it can abstain, the startup claim is "
        "held by two tests that both skip, i.e. by nothing. The only admissible "
        "precondition is `VENV_CONSOLE_SCRIPT.exists()`."
    )

    sensing = section_six_load_sensing(text)
    assert sensing == [], (
        f"Section 6's code senses host load or worker identity: {sensing}. Even without a "
        "skip, that is an abstention -- a census narrowed under load reports itself as a "
        "pass."
    )


def test_the_abstention_walk_is_not_vacuous() -> None:
    """A walk that finds nothing everywhere is indistinguishable from a walk
    that is broken, and would pass the guard above forever.

    `expertise/product.yaml`: *a uniform negative across a population expected
    to be split is the signature of a dead instrument.* Section 6 legitimately
    carries the build-absent precondition in two places, so the split is
    available on the live tree: the walk must FIND them, and must classify them
    as sanctioned.
    """
    found = section_six_abstentions(IMPORT_BOUNDARIES.read_text())
    assert found, (
        "the walk found no abstention at all in Section 6, which carries the "
        "`VENV_CONSOLE_SCRIPT.exists()` precondition in its module-scope fixture and in "
        "its planted-import control. The walk is dead, so the guard above proves nothing."
    )
    assert {item.function for item in found} >= {
        "help_imports",
        "test_a_planted_eager_import_reddens_section_6",
    }, f"the walk missed a known abstention: {[str(item) for item in found]}"
    assert all(item.sanctioned for item in found), (
        f"a live abstention is not the sanctioned one: {[str(item) for item in found]}"
    )


def plant_in_section_six(text: str, function: str, snippet: str) -> str:
    """Insert *snippet* into *function*'s body, after its docstring."""
    tree = ast.parse(text)
    node = next(
        item
        for item in ast.walk(tree)
        if isinstance(item, ast.FunctionDef) and item.name == function
    )
    indent = " " * node.body[0].col_offset
    lines = text.splitlines()
    planted = [indent + line if line else "" for line in snippet.strip("\n").splitlines()]
    at = node.body[0].end_lineno or node.body[0].lineno
    return "\n".join([*lines[:at], *planted, *lines[at:]]) + "\n"


def plant_decorator_on(text: str, function: str, decorator: str) -> str:
    tree = ast.parse(text)
    node = next(
        item
        for item in ast.walk(tree)
        if isinstance(item, ast.FunctionDef) and item.name == function
    )
    first = node.decorator_list[0].lineno if node.decorator_list else node.lineno
    lines = text.splitlines()
    return "\n".join([*lines[: first - 1], decorator, *lines[first - 1 :]]) + "\n"


#: The four bypasses, planted into the SAME function of the LIVE file, so each
#: red is the bypass a real agent would write and not a toy. `getloadavg` is the
#: original case the string guard caught; `PYTEST_XDIST_WORKER` is the one it
#: waved through; the decorator is the same proposition moved out of the body,
#: where an inline-call check would miss it; the bare conditional return is
#: abstention with no pytest API at all.
ABSTENTION_PLANTS: Final = (
    (
        "getloadavg",
        "inline",
        """
if os.getloadavg()[0] > 2.0:
    pytest.skip("host is loaded; cannot census reliably")
""",
    ),
    (
        "PYTEST_XDIST_WORKER",
        "inline",
        """
worker = os.environ.get("PYTEST_XDIST_WORKER")
if worker:
    pytest.skip(f"parallel session: this is xdist worker {worker}")
""",
    ),
    (
        "skipif decorator",
        "decorator",
        '@pytest.mark.skipif(os.environ.get("PYTEST_XDIST_WORKER") is not None, reason="xdist")',
    ),
    (
        "conditional return",
        "inline",
        """
if help_imports.total > 0:
    return
""",
    ),
)


@pytest.mark.parametrize(("label", "kind", "snippet"), ABSTENTION_PLANTS)
def test_every_abstention_mechanism_reddens_the_companion_guard(
    label: str, kind: str, snippet: str
) -> None:
    """The RED, four ways, and the second case is the one that matters.

    An independent verifier planted case 2 -- the xdist skip -- and the previous
    string-matching guard reported `1 passed` while Section 6 reported
    `3 skipped` on every worker. If any of these four stops reddening, this
    guard has decayed back into a phrase match and Section 6 can be taught to
    abstain again.
    """
    target = "test_help_imports_no_third_party_package_outside_the_pin"
    text = IMPORT_BOUNDARIES.read_text()
    planted = (
        plant_in_section_six(text, target, snippet)
        if kind == "inline"
        else plant_decorator_on(text, target, snippet)
    )
    assert planted != text, f"the {label} plant did not modify the source"

    unsanctioned = [item for item in section_six_abstentions(planted) if not item.sanctioned]
    assert [item for item in unsanctioned if item.function == target], (
        f"the {label} bypass was NOT caught: {[str(item) for item in unsanctioned]}. This is "
        "the exact defect this guard was rewritten to end -- a guard that catches one named "
        "mechanism answers 'is this STRING gone', not 'is this CLAIM gone' (`B-106`)."
    )
    # And the same plant leaves the LIVE tree clean, so the red is the plant's.
    assert [item for item in section_six_abstentions(text) if not item.sanctioned] == []


def test_the_sanctioned_precondition_cannot_be_used_as_a_trojan() -> None:
    """Keying on the CONDITION rather than on the function name, asserted.

    The obvious next bypass is to write the load abstention INSIDE the fixture
    that is already permitted to skip. A name-keyed allowlist would wave that
    through; this one does not, because what is sanctioned is the proposition
    `the build is absent`, not the identity of the function stating it.
    """
    text = IMPORT_BOUNDARIES.read_text()
    planted = plant_in_section_six(
        text,
        "help_imports",
        'if os.environ.get("PYTEST_XDIST_WORKER"):\n    pytest.skip("not under xdist")\n',
    )
    caught = [item for item in section_six_abstentions(planted) if not item.sanctioned]
    assert [item for item in caught if item.function == "help_imports"], (
        f"an xdist skip inside the sanctioned fixture was accepted: {[str(i) for i in caught]}"
    )


def test_load_sensing_reddens_even_without_a_skip() -> None:
    """An abstention that reports itself as a pass: narrow the census under
    load, assert nothing, stay green. No `pytest.skip` is involved, so the
    abstention walk above is blind to it by construction -- which is why the
    load-sensing rule is a second, separate proposition rather than a
    convenience."""
    text = IMPORT_BOUNDARIES.read_text()
    assert section_six_load_sensing(text) == []
    planted = plant_in_section_six(
        text,
        "test_help_import_count_stays_under_the_ceiling",
        "if os.getloadavg()[0] > 4.0:\n    help_imports = help_imports._replace(total=0)\n",
    )
    assert section_six_load_sensing(planted), "a planted `os.getloadavg()` was not seen"


# --------------------------------------------------------------------------- #
# AC20 -- no bare wall-clock claim about the gate survives in TESTING.md
# --------------------------------------------------------------------------- #

#: The SUBJECT of the forbidden proposition: the gate as a whole. Deliberately
#: NOT every duration in the document -- `TESTING.md`'s B-034 forensics quote a
#: single subprocess call at 0.245s vs 15.8s and an 84-test band at 14.49s vs
#: 544.59s, and those are microbenchmarks stated WITH their conditions. A guard
#: that reddened on those would be deleted the first time someone recorded a
#: measurement properly, and then it would guard nothing.
CLAIM_SUBJECT: Final[re.Pattern[str]] = re.compile(
    r"make\s+(ci|cover|test)\b|the\s+(?:\w+\s+)?(?:full\s+|local\s+|whole\s+)?(?:gate|suite)\b",
    re.IGNORECASE,
)

#: The PREDICATE: a duration, however spelled. `B-106` survived `B-101` because
#: an exact-phrase grep answers "is this STRING gone", not "is this CLAIM gone",
#: so this matches the shape rather than the sentence that was deleted.
CLAIM_DURATION: Final[re.Pattern[str]] = re.compile(
    r"(~|about\s+|roughly\s+|around\s+)\s*\d+(?:\.\d+)?\s*(?:s\b|sec\w*|m\b|min\w*)",
    re.IGNORECASE,
)

#: How close the subject and the duration must be to count as one claim.
CLAIM_WINDOW: Final = 160


def wall_clock_claims(text: str) -> list[str]:
    """Every "<the gate> ... <duration>" proposition in *text*, with context."""
    findings: list[str] = []
    for duration in CLAIM_DURATION.finditer(text):
        window = text[max(0, duration.start() - CLAIM_WINDOW) : duration.start()]
        subject = CLAIM_SUBJECT.search(window)
        if subject is None:
            continue
        line = text.count("\n", 0, duration.start()) + 1
        findings.append(f"line {line}: ...{window[subject.start() :]}{duration.group(0)}...")
    return findings


def test_testing_md_states_no_bare_wall_clock_claim_about_the_gate() -> None:
    """AC20. `TESTING.md` claimed `make cover` ~77s and `make ci` ~80s. `X-109`
    corrected that figure ON THE RECORD to ~152 s and the file never followed,
    leaving a documented number wrong by roughly 6x -- and it is the one class
    of documented figure a "re-run the command and compare" mechanism
    structurally cannot check, because re-running `make ci` inside a doc test is
    neither cheap nor deterministic."""
    findings = wall_clock_claims(TESTING_DOC.read_text())
    assert findings == [], (
        "TESTING.md states a wall-clock figure for the gate. A bare duration in prose "
        "cannot be kept true; point at the protocol and perf/gate-timings.jsonl instead. "
        f"Offenders: {findings}"
    )


@pytest.mark.parametrize(
    "planted",
    [
        pytest.param(
            "On a typical laptop the full gate takes about 90 seconds.", id="ac20-example"
        ),
        pytest.param(
            "`make cover` now finishes in roughly 4 min on this host.", id="different-unit"
        ),
        pytest.param(
            "Expect the whole suite to run in around 300 s end to end.", id="no-make-token"
        ),
    ],
)
def test_a_differently_worded_claim_reddens_the_guard(planted: str) -> None:
    """AC20's RED, and the criterion is explicit that an exact-phrase guard which
    only catches the sentence just deleted FAILS it. None of these three is the
    sentence that was removed; two name no `make` target at all."""
    findings = wall_clock_claims(f"# heading\n\nSome context.\n\n{planted}\n")
    assert findings, f"the guard did not notice: {planted!r}"


def test_the_guard_does_not_flag_a_microbenchmark_with_its_conditions() -> None:
    """The negative control. Without this the guard would be tuned by whoever it
    first annoyed, and the useful half would go with it."""
    benign = (
        "A single isolated `info` subprocess call measured 0.245s uninstrumented vs "
        "15.8s instrumented (~65x); the 84-test band measured 14.49s vs 544.59s."
    )
    assert wall_clock_claims(benign) == []


# --------------------------------------------------------------------------- #
# The harness is executable, not merely present
# --------------------------------------------------------------------------- #


def test_the_harness_refuses_an_unknown_target_rather_than_measuring_something_else() -> None:
    result = subprocess.run(  # noqa: S603 - this interpreter, a literal argv
        [sys.executable, str(SCRIPTS_DIR / "measure_gate.py"), "--target", "not-a-target"],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO_ROOT,
    )
    assert result.returncode != 0
    assert "not-a-target" in result.stderr


def test_the_gate_timing_target_is_not_a_prerequisite_of_ci() -> None:
    """Design §3, asserted rather than trusted to a comment. `make gate-timing`
    passes `--baseline`, which REFUSES on a host it cannot verify quiet -- so
    wiring it into `ci` would make the gate refuse to run on any loaded box."""
    text = MAKEFILE.read_text()
    assert re.search(r"^gate-timing:", text, re.MULTILINE), "the gate-timing target is gone"
    ci_line = next(line for line in text.splitlines() if line.startswith("ci:"))
    assert "gate-timing" not in ci_line, f"gate-timing joined `ci`'s prerequisites: {ci_line}"


def test_perf_is_not_shipped_in_the_sdist() -> None:
    """`perf/` is dev data. Adding it would change the distributed artifact,
    which scripts/assert_artifacts.py gates in CI's `build` job."""
    include = re.search(
        r"\[tool\.hatch\.build\.targets\.sdist\]\s*\ninclude\s*=\s*\[(.*?)\]",
        PYPROJECT.read_text(),
        re.DOTALL,
    )
    assert include is not None
    assert "perf" not in include.group(1)


def test_the_startup_test_abstains_rather_than_failing_on_a_loaded_host() -> None:
    """The instrument repair, pinned. `B-098` names the cost exactly: a control
    that goes red without a defect costs more than one that stays green, because
    a phantom red gets chased into a spec."""
    text = CLI_SPINE.read_text()
    assert "def startup_gate_abstention_reason" in text
    assert "pytest.skip(reason)" in text, (
        "the startup budget no longer abstains; it will flake again the moment the host is "
        "busy, and its own measured spread (28.3 ms) exceeds any headroom it can have"
    )
    assert "PYTEST_XDIST_WORKER" in text, (
        "the abstention does not know about xdist, so under `-n auto` it will measure "
        "wall-clock while seven sibling workers saturate the box"
    )


# --------------------------------------------------------------------------- #
# PDF-42 -- the EXECUTION RECEIPT: what the run DID, not what the source SAYS
#
# WHY A SUBPROCESS AND A JUNIT XML, when four checks already read this file.
#
# Every check above observes the SOURCE: the banner is present, the `def` is
# present, no abstaining decorator, no load-sensing literal. All four are honest
# and all four are blind in the same direction, and `d933b5abdd` is the filed
# proof: `@pytest.mark.parametrize("help_imports", [])` overrides the
# module-scoped fixture with an argument of ZERO values, so pytest collects zero
# items for that function -- while the `def` stays in the text, `parametrize` is
# not an abstaining decorator, and no AST walk over a function BODY can see a
# test that stopped existing at COLLECTION time.
#
# **No lengthening of any list reaches that.** A longer list is what
# `b5d1027aa1` needed; this one needs a different observation point. So the
# section is RUN, in a real pytest subprocess, and the JUnit XML is read back:
# a test that did not run is absent, and absence is exactly what the source-text
# check cannot distinguish from presence.
#
# THE THIRD CLAUSE IS THE ONE THAT MAKES THIS A PROOF. Asserting "the roster ran
# and nothing skipped" is worth nothing if the subprocess ran SERIALLY, because
# the whole item is that `-n auto` is the condition under which the shipped
# wall-clock control silently skips. So the receipt also asserts the run was
# genuinely parallel, and `test_the_receipt_can_tell_a_serial_run_from_a_-
# parallel_one` forces the same subprocess serial and requires that clause to
# FAIL. Without that red, "it ran in parallel" is an assertion that could be
# trivially true and nobody would know.
#
# The receipt passes NO `-n` of its own -- `pyproject.toml`'s `addopts` supplies
# `-n auto`, exactly as it does for `make test` and `make ci`. `-c` pins that
# config explicitly because a target under `tmp_path` would otherwise make
# pytest root itself there, find no config, and run serial; the parallelism
# clause is what catches that, which is the second reason it is not optional.
#
# WHERE THIS MAY NOT LIVE: not in Section 6. Reading `PYTEST_XDIST_WORKER` there
# would be an offender under that section's own load-sensing rule -- correctly,
# and it is stated here so nobody rediscovers it as a surprise.
# --------------------------------------------------------------------------- #

#: A pytest-xdist worker id, as recorded by the receipt plugin below.
#:
#: **NOT the JUnit `hostname` attribute.** `D3a` offered that as the cheap
#: mechanism -- "the `hostname` attribute pytest-xdist writes on each
#: `testcase` (a worker id such as `gw0`)" -- and it does not exist:
#: pytest-xdist 3.8.0 writes `hostname` once, on the `<testsuite>` element, and
#: it is the MACHINE name (`station-01`) in both a parallel and a serial run.
#: Measured, not assumed. So this takes `D3a`'s second sanctioned option, a
#: receipt written by a hook OUTSIDE Section 6, which has the additional virtue
#: of being a positive record rather than an attribute that might quietly stop
#: being emitted.
XDIST_WORKER_ID: Final[re.Pattern[str]] = re.compile(r"^gw\d+$")

#: A pytest plugin, written to `tmp_path` and loaded with `-p`, that records
#: which worker process each test actually ran in.
#:
#: It lives OUTSIDE Section 6 deliberately. Reading `PYTEST_XDIST_WORKER` inside
#: Section 6 would -- correctly -- be an offender under that section's own
#: load-sensing rule, so the observation has to be made from the outside. One
#: file per worker, so eight workers appending concurrently cannot interleave a
#: line, and the SET OF FILES is itself the parallelism evidence.
RECEIPT_PLUGIN_SOURCE: Final = r"""
import os
from pathlib import Path


def pytest_runtest_logreport(report):
    directory = os.environ.get("PDF42_RECEIPT_DIR")
    if not directory:
        return
    worker = os.environ.get("PYTEST_XDIST_WORKER", "<serial>")
    with (Path(directory) / (worker + ".txt")).open("a") as handle:
        handle.write(report.nodeid + "\t" + worker + "\n")
"""


class ReceiptCase(NamedTuple):
    """One `testcase` element, reduced to what the three clauses need."""

    name: str
    skipped: bool


def parse_receipt(xml_path: Path) -> dict[str, ReceiptCase]:
    """`{test function name: ReceiptCase}` from a JUnit XML.

    Parametrised ids (`test_foo[bar]`) collapse onto the function name, because
    the roster is a roster of FUNCTIONS. A function that collected zero items
    contributes no `testcase` at all and is therefore simply absent -- which is
    the `d933b5abdd` signature this receipt exists to see.
    """
    root = ElementTree.parse(xml_path).getroot()
    cases: dict[str, ReceiptCase] = {}
    for case in root.iter("testcase"):
        name = (case.get("name") or "").split("[")[0]
        if not name:
            continue
        skipped = case.find("skipped") is not None
        previous = cases.get(name)
        cases[name] = ReceiptCase(
            name=name, skipped=skipped or (previous.skipped if previous else False)
        )
    return cases


def parse_worker_receipt(receipt_dir: Path) -> dict[str, set[str]]:
    """`{test function name: {worker ids it ran on}}`, from the plugin's files."""
    seen: dict[str, set[str]] = {}
    for path in sorted(receipt_dir.glob("*.txt")):
        for line in path.read_text().splitlines():
            if not line.strip():
                continue
            nodeid, _, worker = line.partition("\t")
            name = nodeid.rpartition("::")[2].split("[")[0]
            seen.setdefault(name, set()).add(worker)
    return seen


def run_receipt(
    target: Path,
    xml: Path,
    roster: list[str],
    *,
    extra: tuple[str, ...] = (),
) -> tuple[subprocess.CompletedProcess[str], dict[str, ReceiptCase], dict[str, set[str]]]:
    """Run pytest over *target*, selecting *roster*, and read the XML back.

    **No `-n` argument is passed.** That is the point: the condition under test
    is the project's own default parallelism, so it must come from the project's
    own config and not from this call.
    """
    workspace = xml.parent
    plugin_dir = workspace / "receipt_plugin"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "pdf42_receipt_plugin.py").write_text(RECEIPT_PLUGIN_SOURCE)
    receipt_dir = workspace / f"{xml.stem}-workers"
    receipt_dir.mkdir(parents=True, exist_ok=True)

    argv = [
        sys.executable,
        "-m",
        "pytest",
        "-c",
        str(REPO_ROOT / "pyproject.toml"),
        "--rootdir",
        str(REPO_ROOT),
        str(target),
        "-k",
        " or ".join(roster),
        "--junitxml",
        str(xml),
        "-p",
        "no:cacheprovider",
        "-p",
        "pdf42_receipt_plugin",
        "-q",
        *extra,
    ]
    # The real `tests/` on PYTHONPATH, because the module under observation
    # imports a sibling test module (`test_license_policy`) that pytest would
    # otherwise only make importable for a file sitting in that same directory.
    env = dict(os.environ)
    # SCRUB the parent's xdist identity, and this is load-bearing rather than
    # hygiene. This test itself runs on a worker under `-n auto`, so
    # `PYTEST_XDIST_WORKER=gw3` (say) is already in `os.environ` and a plain
    # copy hands it to the child. A child forced SERIAL would then report its
    # parent's worker id and the parallelism clause would pass on a serial run
    # -- the receipt would certify the very condition it exists to detect.
    # `test_the_receipt_can_tell_a_serial_run_from_a_parallel_one` found exactly
    # that, which is the argument for having written it.
    #
    # Note the scrubbed keys are `PYTEST_XDIST_*` only. `COVERAGE_PROCESS_*` is
    # deliberately left alone: `tests/test_coverage_policy.py` pins the number of
    # modules that scrub THOSE at exactly one, and a second one would weaken a
    # shipped control to make this test convenient.
    for key in [name for name in env if name.startswith("PYTEST_XDIST")]:
        del env[key]
    parts = [str(REPO_ROOT / "tests"), str(plugin_dir)]
    existing = env.get("PYTHONPATH")
    if existing:
        parts.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    env["PDF42_RECEIPT_DIR"] = str(receipt_dir)
    completed = subprocess.run(  # noqa: S603 - this interpreter, a literal argv
        argv, capture_output=True, text=True, check=False, cwd=REPO_ROOT, env=env
    )
    cases = parse_receipt(xml) if xml.exists() else {}
    return completed, cases, parse_worker_receipt(receipt_dir)


def scratch_import_boundaries(tmp_path: Path, text: str) -> Path:
    """A planted copy of `test_import_boundaries.py` that still resolves its own
    `REPO_ROOT`, so Section 6 measures a real build rather than skipping.

    The file computes `REPO_ROOT = Path(__file__).resolve().parent.parent` and
    Section 6 censuses `REPO_ROOT/.venv/bin/pdftooling`. A copy dropped straight
    into `tmp_path` would look for a build that is not there and take the
    sanctioned build-absent skip -- which would redden the receipt for a reason
    that has nothing to do with the planted defect, i.e. it would "pass" whether
    or not the plant was caught. So the copy is given the two directory levels
    the file expects and the real venv is symlinked in.
    """
    root = tmp_path / "scratch-root"
    (root / "tests").mkdir(parents=True, exist_ok=True)
    venv = root / ".venv"
    if not venv.exists():
        venv.symlink_to(REPO_ROOT / ".venv")
    # A UNIQUE module name, and this is a correctness requirement rather than
    # tidiness. `run_receipt` puts the real `tests/` on PYTHONPATH, so a copy
    # keeping the original basename would be shadowed by the REAL module on
    # import -- the subprocess would silently run the UNPLANTED file, every red
    # below would go green, and the receipt would look proven while testing
    # nothing.
    target = root / "tests" / "test_import_boundaries_pdf42_scratch.py"
    target.write_text(text)
    return target


def skip_without_a_build() -> None:
    """The one sanctioned precondition, shared by every receipt arm below.

    Identical in kind to Section 6's own: there is no build to census, so there
    is nothing to take a receipt of. `PLAN.md` 10.1 rule 5 -- absent
    precondition, skip with a reason, never pass. This is NOT an abstention on
    load or on worker identity, and it deliberately does not consult either.
    """
    console_script = REPO_ROOT / ".venv" / "bin" / "pdftooling"
    if not console_script.exists():
        pytest.skip(f"no console script at {console_script}; run `uv sync`.")


def test_the_section_six_roster_actually_ran_under_the_default_parallelism(
    tmp_path: Path,
) -> None:
    """AC8. The criterion that distinguishes this spec from the thing it
    replaces: not "a control exists" but "the control RAN".

    `53b321dd03`'s open half was never that the 325 ms budget was the wrong
    number -- it is that NOTHING RUNS IT. `tests/test_cli_spine.py` skips on
    every xdist worker and `-n auto` is the project default, so the only control
    that can see latency executes nowhere, locally or on any CI leg. Section 6
    was named as the thing that runs instead. This asserts that claim instead of
    repeating it.
    """
    skip_without_a_build()
    roster = section_six_test_names(IMPORT_BOUNDARIES.read_text())
    assert roster, "the derived roster is empty; there is nothing to take a receipt of"

    completed, cases, workers = run_receipt(IMPORT_BOUNDARIES, tmp_path / "receipt.xml", roster)
    context = f"\nstdout:\n{completed.stdout[-3000:]}\nstderr:\n{completed.stderr[-2000:]}"

    absent = [name for name in roster if name not in cases]
    assert absent == [], (
        f"Section 6 members produced NO testcase at all: {absent}. Absence and silence are "
        "the same thing here: a member that collects zero items (an empty `parametrize` "
        "over a fixture name -- `d933b5abdd`) leaves its `def` in the source and disappears "
        f"from the run. Derived roster was {roster}.{context}"
    )

    skipped = sorted(name for name in roster if cases[name].skipped)
    assert skipped == [], (
        f"Section 6 members SKIPPED under the project's default parallelism: {skipped}. "
        "This section is what runs instead of the wall-clock startup test precisely "
        "because that one skips on every xdist worker. A replacement that also skips "
        "leaves the startup claim held by nothing, which is the defect PDF-42 "
        f"exists to close.{context}"
    )

    unrecorded = [name for name in roster if name not in workers]
    assert unrecorded == [], (
        f"the receipt plugin recorded no worker for {unrecorded}; the parallelism clause "
        f"would be judging an empty set. Recorded: {workers}.{context}"
    )
    # Each member is recorded TWICE: once by the worker that ran it, and once by
    # the xdist CONTROLLER, which re-emits every report it collects and has no
    # `PYTEST_XDIST_WORKER` of its own (so it lands in `<serial>.txt`). The
    # clause is therefore "every member ran on at least one real worker", not
    # "every recorded id is a worker" -- the latter would be red on every
    # parallel run, i.e. exactly backwards.
    on_workers = {
        name: sorted(worker for worker in workers[name] if XDIST_WORKER_ID.match(worker))
        for name in roster
    }
    serial_only = sorted(name for name, ids in on_workers.items() if not ids)
    assert serial_only == [], (
        f"the receipt run was NOT parallel for {serial_only}. Every roster member should "
        "have run inside a pytest-xdist worker (`gw0`, `gw1`, ...). A serial run proves "
        "nothing here, because the whole item is that the shipped wall-clock control skips "
        "*under `-n auto`*. Most likely `addopts` was not picked up -- check the `-c` "
        f"argument in `run_receipt`. Recorded: {workers}.{context}"
    )


def test_the_receipt_reddens_when_a_roster_member_is_taught_to_skip(tmp_path: Path) -> None:
    """AC8 RED 1. A planted `skipif` on a roster member: the skipped clause
    fails and names it.

    This is the mechanism the source-text checks CAN also see -- and it is
    included anyway, because a receipt that only reddened on the exotic case
    would leave the ordinary one resting on the older instrument.
    """
    skip_without_a_build()
    target = "test_help_import_count_stays_under_the_ceiling"
    planted = plant_decorator_on(
        IMPORT_BOUNDARIES.read_text(),
        target,
        '@pytest.mark.skipif(True, reason="planted by PDF-42 AC8 RED 1")',
    )
    copy = scratch_import_boundaries(tmp_path, planted)
    roster = section_six_test_names(planted)
    assert target in roster

    _, cases, _workers = run_receipt(copy, tmp_path / "red1.xml", roster)
    assert target in cases, f"the planted member vanished instead of skipping: {sorted(cases)}"
    assert cases[target].skipped, (
        f"a `skipif(True)` planted on {target} did NOT show as skipped in the receipt. "
        "The receipt cannot see an abstention, so it is not a receipt."
    )


def test_the_receipt_reddens_on_collection_time_silencing(tmp_path: Path) -> None:
    """AC8 RED 2, and AC13: `d933b5abdd`, at the observation point that can see
    it -- with the source-text check asserted to STILL PASS on the same tree.

    That contrast is the entire criterion. The `def` is still in the text, so
    `assert f"def {name}" in text` is green; `parametrize` is not in
    `ABSTAINING_DECORATORS`, so the abstention walk is green; the derived roster
    still lists it, because it is still DEFINED. And the test does not exist at
    runtime. Only the receipt can tell.
    """
    skip_without_a_build()
    target = "test_help_import_count_stays_under_the_ceiling"
    planted = plant_decorator_on(
        IMPORT_BOUNDARIES.read_text(),
        target,
        '@pytest.mark.parametrize("help_imports", [])',
    )

    # The half that PASSES, asserted, because it is what makes the red meaningful.
    assert f"def {target}" in planted, "the source-text check should be unaffected"
    assert target in section_six_test_names(planted), "the derived roster still lists it"
    assert [item for item in section_six_abstentions(planted) if not item.sanctioned] == [], (
        "the abstention walk should see nothing -- `parametrize` is not an abstention"
    )

    # The half that FAILS.
    copy = scratch_import_boundaries(tmp_path, planted)
    roster = section_six_test_names(planted)
    _, cases, _workers = run_receipt(copy, tmp_path / "red2.xml", roster)

    others = [name for name in roster if name != target and name in cases]
    assert others, (
        "the whole planted run collected nothing, so any verdict about "
        f"{target} in particular proves nothing. Receipt: {sorted(cases)}"
    )

    # WHICH clause reddens is version-dependent, and PDF-42 MEASURED it rather
    # than inheriting the filed description. `d933b5abdd` (and this spec's E4)
    # say an empty `parametrize` collects ZERO items, so the member would be
    # ABSENT. On pytest 8.x / xdist 3.8.0 it is not: pytest emits one item named
    # `<test>[NOTSET]` and SKIPS it, "got empty parameter set for (help_imports)".
    # Both outcomes are the same defect -- the test does not run -- and the
    # receipt reddens either way, because its clauses are "present AND not
    # skipped". Asserting the disjunction is what makes this control survive the
    # next pytest that changes its mind about which of the two it does.
    ran = target in cases and not cases[target].skipped
    assert not ran, (
        f"an empty `parametrize` over a fixture name left {target} RUNNING normally. This "
        "red is not reproducing the filed bypass, so the receipt is not being proven "
        f"against it. Receipt entry: {cases.get(target)}"
    )


def test_the_receipt_can_tell_a_serial_run_from_a_parallel_one(tmp_path: Path) -> None:
    """AC8 RED 3. Force the same subprocess serial with `-p no:xdist`: the
    parallelism clause must FAIL.

    Without this, "the run was parallel" could be trivially true -- an assertion
    that cannot fail is not an assertion, and two of this cycle's criteria were
    already found structurally unfailable.
    """
    skip_without_a_build()
    roster = section_six_test_names(IMPORT_BOUNDARIES.read_text())
    # `-n 0`, NOT `-p no:xdist`, and the difference is not cosmetic: disabling the
    # plugin makes pytest reject the `-n auto` it still inherits from `addopts`
    # ("unrecognized arguments: -n") and the subprocess dies at argument parsing
    # having collected nothing. An empty receipt is not a serial receipt, and a
    # control that "passes" because the run never happened is the exact shape
    # this file exists to refuse. `-n 0` keeps the plugin loaded and runs the
    # items in-process, which is what "serial" has to mean here.
    _, cases, workers = run_receipt(
        IMPORT_BOUNDARIES, tmp_path / "serial.xml", roster, extra=("-n", "0")
    )
    assert cases, "the serial run collected nothing, so there is no receipt to judge"
    observed = sorted({worker for workers_for in workers.values() for worker in workers_for})
    assert observed, "the plugin recorded nothing at all, so this red proves nothing"
    assert not any(XDIST_WORKER_ID.match(worker) for worker in observed), (
        f"an `-n 0` run still reported xdist worker ids {observed}. The parallelism clause "
        "cannot tell a serial run from a parallel one, so it proves nothing when it passes. "
        "If this fired after a refactor, check that `run_receipt` still scrubs "
        "`PYTEST_XDIST_*` from the child env: the parent's id leaks in otherwise, and the "
        "clause then certifies a serial run as parallel."
    )


# --------------------------------------------------------------------------- #
# PDF-42 -- the load-sensing matcher is a PROPOSITION, and the proof is the hole
# it used to have
# --------------------------------------------------------------------------- #

#: The exact tuple this file shipped before PDF-42, kept ONLY so the repair can
#: be measured against the REAL hole rather than a hypothetical one. `PDF-29`'s
#: own lesson, one turn on: a control that was never observed red is not a
#: control, and a repair that was never observed closing something is not a
#: repair.
PRE_PDF42_LOAD_SENSING_LITERALS: Final = ("PYTEST_XDIST_WORKER", "XDIST_WORKER", "loadavg")

#: The filed bypass (`b5d1027aa1`), the two siblings around it, and -- the one
#: that makes this a proposition rather than a fourth literal -- keys nobody has
#: filed. pytest-xdist sets `PYTEST_XDIST_TESTRUNUID` on EVERY worker.
LOAD_SENSING_CASES: Final = (
    # (key, did the pre-PDF-42 three-literal tuple contain it as a substring?)
    ("PYTEST_XDIST_WORKER", True),  # the original; the old tuple caught this one
    ("PYTEST_XDIST_TESTRUNUID", False),  # b5d1027aa1: the FILED bypass
    ("PYTEST_XDIST_WORKER_COUNT", True),  # contains XDIST_WORKER, so the old tuple saw it
    ("PYTEST_XDIST_AUTO_NUM_WORKERS", False),  # unfiled sibling
    ("PYTEST_NUMPROCESSES", False),  # unfiled, and not an xdist-shaped name at all
    ("PYTEST_WORKERINPUT", False),  # unfiled; xdist's own config channel
    ("EXECNET_DEBUG", False),  # unfiled; xdist's transport, the next name for the idea
    ("gw3", False),  # the worker ID VALUE rather than a key
)

#: Strings Section 6 legitimately contains and which the matcher must NOT flag,
#: including two ordinary ENVIRONMENT KEYS -- the proposition is *branching on
#: worker identity or host load*, not *touching the environment*, and the
#: difference has to be asserted rather than asserted-about. A matcher that
#: forbade these would make the section unable to run its own probe, so the next
#: engineer would revert it and the hole would reopen.
#:
#: `COVERAGE_PROCESS_START` would be the most on-the-nose env-key sample here
#: and is deliberately NOT used: `tests/test_coverage_policy.py` pins that
#: literal as an `ast.Constant` ANYWHERE under `tests/` to count the modules
#: that scrub the coverage environment, so quoting it as sample data makes this
#: file read as a second scrub site and reddens a shipped control. Observed, in
#: this spec's own `make ci`. The guard is right and the sample was wrong.
LOAD_SENSING_NON_CASES: Final = (
    "imported package",
    "--help",
    "importtime",
    "pdf_tooling",
    "PYTHONPATH",
    "PDF_TOOLING_SAMPLES_DIR",
    "no console script at {path}; run `uv sync`.",
)


@pytest.mark.parametrize(("key", "old_tuple_caught_it"), LOAD_SENSING_CASES)
def test_the_load_sensing_matcher_is_a_proposition_not_a_list(
    key: str, old_tuple_caught_it: bool
) -> None:
    """AC12. Every case above is caught by the SHAPE, and the cases the old
    three-literal tuple missed are recorded as having missed.

    The second column is the free red `AC11` asks for: it asserts, per key, that
    the pre-PDF-42 tuple genuinely did NOT contain it as a substring. That is
    what makes this a proof that a real hole was closed rather than a
    restatement that the new pattern matches things.
    """
    assert LOAD_SENSING_LITERAL_PATTERN.search(key) is not None, (
        f"{key!r} is an environment key that senses worker identity or host load and the "
        "matcher does not see it. A census narrowed on it would empty itself under `-n "
        "auto` and report a pass."
    )
    old_would_catch = any(token in key for token in PRE_PDF42_LOAD_SENSING_LITERALS)
    assert old_would_catch is old_tuple_caught_it, (
        f"the recorded pre-PDF-42 disposition of {key!r} is wrong: the old tuple "
        f"{'did' if old_would_catch else 'did not'} contain it as a substring. Five of the "
        "eight cases above were INVISIBLE to the old tuple; if that stops being true the "
        "table has drifted and the repair is no longer being measured against the real hole."
    )


@pytest.mark.parametrize("text", LOAD_SENSING_NON_CASES)
def test_the_load_sensing_matcher_does_not_fire_on_section_sixs_own_strings(text: str) -> None:
    """AC12's other half. The proposition is *branching on worker identity or
    host load*, not *touching the environment*.

    Section 6's probe legitimately does `env = dict(os.environ)` and passes it
    to a subprocess -- that is how the census is taken at all. A matcher that
    flagged it would be reverted by the next engineer, and the hole this spec
    closed would reopen with the revert.
    """
    assert LOAD_SENSING_LITERAL_PATTERN.search(text) is None, (
        f"the matcher fires on {text!r}, which is ordinary Section 6 content. Over-matching "
        "gets a guard deleted just as reliably as under-matching gets it bypassed."
    )


def test_the_environ_passthrough_in_section_six_is_not_flagged() -> None:
    """AC12, asserted against the LIVE file rather than against a sample string.

    `dict(os.environ)` is an AST `Attribute`, not a string constant, so it is
    outside the literal matcher by construction -- but "by construction" is an
    argument, and the argument is what this file exists to stop trusting.
    """
    text = IMPORT_BOUNDARIES.read_text()
    assert "dict(os.environ)" in text, (
        "Section 6 no longer passes the environment through to its probe; this control is "
        "asserting against a shape that is gone and must be re-pointed."
    )
    assert section_six_load_sensing(text) == [], (
        "the post-PDF-42 matcher flags something in the live Section 6: "
        f"{section_six_load_sensing(text)}"
    )


def test_the_filed_bypass_reddens_the_repaired_guard_and_passed_the_old_one(
    tmp_path: Path,
) -> None:
    """AC11. `b5d1027aa1`, planted as the real bypass and driven both ways.

    The plant is a census narrowed on `PYTEST_XDIST_TESTRUNUID` with **no skip,
    no return and no `if` statement** -- a conditional expression, so the
    abstention walk is blind to it by construction and only the load-sensing
    rule can see it. That is the same reason the load-sensing rule exists as a
    second proposition rather than as a convenience.
    """
    text = IMPORT_BOUNDARIES.read_text()
    assert section_six_load_sensing(text) == [], "the live tree must be clean first"

    planted = plant_in_section_six(
        text,
        "test_help_import_count_stays_under_the_ceiling",
        "help_imports = help_imports._replace(total=0) "
        'if os.environ.get("PYTEST_XDIST_TESTRUNUID") else help_imports\n',
    )
    assert planted != text, "the plant did not modify the source"

    # It is not an abstention by any mechanism the walk knows about.
    assert [item for item in section_six_abstentions(planted) if not item.sanctioned] == [], (
        "the plant registered as an abstention; then this control is not exercising the "
        "load-sensing rule, which is the arm b5d1027aa1 was filed against."
    )

    # The OLD tuple: green. This is the hole, observed rather than argued.
    old_offenders = [
        token
        for token in PRE_PDF42_LOAD_SENSING_LITERALS
        if token in 'os.environ.get("PYTEST_XDIST_TESTRUNUID")'
    ]
    assert old_offenders == [], (
        "the pre-PDF-42 tuple would have caught this plant, so b5d1027aa1 was not a real "
        "hole and this control proves nothing."
    )

    # The NEW matcher: red, and it names the offender.
    offenders = section_six_load_sensing(planted)
    assert offenders, (
        "the PYTEST_XDIST_TESTRUNUID narrowing was NOT caught by the repaired matcher. "
        "b5d1027aa1 is still open."
    )
    assert any("TESTRUNUID" in offender for offender in offenders), (
        f"the guard reddened but not on the planted key: {offenders}"
    )
    assert any("test_help_import_count_stays_under_the_ceiling" in o for o in offenders), (
        f"the guard did not name the function it found the bypass in: {offenders}"
    )
    _ = tmp_path  # the plant is in-memory; nothing is written, and nothing is stashed


@pytest.mark.parametrize("dropped", ("XDIST", "LOADAVG", "NUMPROCESSES", "EXECNET"))
def test_removing_one_alternative_from_the_matcher_reddens_its_case(dropped: str) -> None:
    """AC12's RED. Rebuild the pattern without one alternative and the
    corresponding case stops being caught.

    A pattern nobody has watched fail is a pattern that might be matching
    everything, or nothing.
    """
    source = MODULE_PATH.read_text()
    assert f'r"{dropped}"' in source, (
        f"{dropped!r} is no longer an alternative in the matcher; this control is pinned to "
        "a shape that has changed and must be re-derived, not deleted."
    )
    narrowed = re.compile(
        "|".join(
            part
            for part in (
                r"XDIST",
                r"LOADAVG",
                r"NUMPROCESSES",
                r"WORKERINPUT",
                r"EXECNET",
                r"\bgw\d+\b",
            )
            if part != dropped
        ),
        re.IGNORECASE,
    )
    sample = {
        "XDIST": "PYTEST_XDIST_TESTRUNUID",
        "LOADAVG": "SOME_LOADAVG_LIMIT",
        "NUMPROCESSES": "PYTEST_NUMPROCESSES",
        "EXECNET": "EXECNET_DEBUG",
    }[dropped]
    assert LOAD_SENSING_LITERAL_PATTERN.search(sample) is not None, (
        f"the shipped matcher does not catch {sample!r}"
    )
    assert narrowed.search(sample) is None, (
        f"dropping {dropped!r} still leaves {sample!r} caught, so that alternative is dead "
        "weight and the matcher is not the proposition it claims to be."
    )


# --------------------------------------------------------------------------- #
# PDF-42 -- AC7: the two ceilings carry their own derivation, or they redden
#
# `MODULE_SELF_US_CEILING` and `TOTAL_IMPORT_US_CEILING` are ceilings on a
# measured quantity, which makes them exactly the kind of constant that gets
# quietly widened the first time it is inconvenient. `STARTUP_BUDGET_MS` already
# has this guard (`test_a_moved_startup_budget_carries_its_measurement`) and the
# reasoning transfers without modification: widening a pin without a measurement
# is how the wall-clock budget Section 6 replaced came to be defended by nothing.
# --------------------------------------------------------------------------- #

#: The two ceilings, in the file that defines them. PDF-55 D5 re-based both:
#: `MODULE_SELF_US_CEILING` -> `MODULE_SELF_RATIO_CEILING_PER_MILLE` (kept as a
#: node, re-derived) and `TOTAL_IMPORT_US_CEILING` -> retired, replaced by
#: `PRODUCT_IMPORT_RATIO_CEILING_PER_MILLE` (a new arm, not a rename) -- this
#: tuple tracks the constants that actually exist at HEAD and does not
#: reference either retired absolute.
PDF42_CEILINGS: Final = (
    "MODULE_SELF_RATIO_CEILING_PER_MILLE",
    "PRODUCT_IMPORT_RATIO_CEILING_PER_MILLE",
    # PDF-68: the TOTAL half. Joining this tuple buys the new constant the
    # existing evidence/distribution/derivation checks and their red control
    # with no new machinery, which is the whole reason it is a tuple.
    "STARTUP_COST_RATIO_CEILING_PER_MILLE",
)

#: Beyond EVIDENCE_TOKENS/DISTRIBUTION_TOKENS: D2 requires the multiplier to be
#: written down and the plant separation to be stated, because "p95 times a
#: factor" is only checkable if the factor is on the page.
PDF42_DERIVATION_TOKENS: Final = ("FACTOR", "SEPARATION", "-n auto", "serial")

#: PDF-68 D9, and this tuple is DELIBERATELY NOT appended to the one above.
#:
#: THE TRAP, recorded because the obvious implementation falls into it.
#: `test_the_pdf42_ceilings_carry_their_measurement` is parametrized over
#: `PDF42_CEILINGS`, so extending `PDF42_DERIVATION_TOKENS` with CLASS/CONTROL
#: would immediately redden the TWO SHIPPED constants, whose landed derivation
#: blocks carry neither token -- and the next step from there is editing a
#: landed derivation block to accommodate a new token, which destroys the
#: evidence that makes a constant checkable in the first place. A ceiling whose
#: block was rewritten to pass a guard is a ceiling with no measurement behind
#: it, which is the defect this whole family exists to prevent.
#:
#: So the requirement lands as a dedicated arm over the NEW constant only. If a
#: future cycle wants CLASS/CONTROL on all three, that is a spec that
#: deliberately back-fills the two shipped blocks with their own class and
#: control, not a tuple edit taken in passing.
PDF68_CEILING: Final = "STARTUP_COST_RATIO_CEILING_PER_MILLE"
PDF68_DERIVATION_TOKENS: Final = ("CLASS", "CONTROL")


def ceiling_block(text: str, name: str) -> tuple[int, str]:
    """(the constant, the comment block immediately above it).

    Deliberately a second parser rather than a generalisation of
    `budget_block()`: that one is `PDF-29`'s, is pinned to a float and to one
    name, and widening it to serve two owners is how a guard acquires a second
    stakeholder and stops being changed when either needs it to change.
    """
    lines = text.splitlines()
    for index, line in enumerate(lines):
        match = re.match(rf"^{name}\s*(?::\s*[\w\[\], ]+\s*)?=\s*([\d_]+)\s*$", line)
        if match:
            value = int(match.group(1).replace("_", ""))
        else:
            # PDF-119 D2: the value lives in the register; the binding is a lookup,
            # on one line or wrapped over three.
            joined = " ".join(part.strip() for part in lines[index : index + 3])
            lookup = re.match(
                rf'^{name}\s*(?::\s*[\w\[\], ]+\s*)?=\s*ceiling\(\s*"([^"]+)"\s*\)', joined
            )
            if not lookup:
                continue
            registered = ceiling(lookup.group(1))
            assert isinstance(registered, int), f"{lookup.group(1)} is not a scalar ceiling"
            value = registered
        start = index
        while start > 0 and lines[start - 1].startswith("#"):
            start -= 1
        return value, "\n".join(lines[start:index])
    raise AssertionError(f"{name} is not defined in {IMPORT_BOUNDARIES.name}")


@pytest.mark.parametrize("name", PDF42_CEILINGS)
def test_the_pdf42_ceilings_carry_their_measurement(name: str) -> None:
    """AC7. Each ceiling has a parseable adjacent block naming date, commit,
    host, interpreter, engine presence, both arms' distributions, its factor and
    its separation from the plant."""
    value, block = ceiling_block(IMPORT_BOUNDARIES.read_text(), name)
    assert value > 0, f"{name} is not a positive ceiling"

    missing = [token for token in EVIDENCE_TOKENS if token not in block]
    assert missing == [], f"{name} = {value} but its block omits {missing}"
    absent = [token for token in DISTRIBUTION_TOKENS if token not in block]
    assert absent == [], f"{name} = {value} but its block omits the distribution field(s) {absent}"
    unstated = [token for token in PDF42_DERIVATION_TOKENS if token not in block]
    assert unstated == [], (
        f"{name} = {value} but its block omits {unstated}. A ceiling set to 'the p95 times a "
        "factor' is only checkable by a reader if BOTH arms and the factor are on the page; "
        "without them the number is indistinguishable from one that was picked."
    )


def test_the_startup_cost_ceiling_names_its_class_and_its_control() -> None:
    """PDF-68 AC16. X-715 condition (4), made checkable instead of prose.

    A frozen ceiling is licensed only if its block names the CLASS of defect it
    exists to catch and the CONTROL that proved it catches it. Prose rots and a
    register of blind spots that nobody can grade is a register that acquires a
    new blind spot silently -- which is exactly what happened here: the class
    this constant holds went undeclared through two previous instrument shapes
    against the same finding.
    """
    _, block = ceiling_block(IMPORT_BOUNDARIES.read_text(), PDF68_CEILING)
    missing = [token for token in PDF68_DERIVATION_TOKENS if token not in block]
    assert missing == [], (
        f"{PDF68_CEILING}'s derivation block omits {missing}. A ceiling on a measured "
        "quantity is licensed by naming the CLASS of regression it catches and the "
        "CONTROL that was observed catching it; without both, the number is "
        "indistinguishable from one that was aimed at whatever the last plant read."
    )


@pytest.mark.parametrize("stripped", PDF68_DERIVATION_TOKENS)
def test_the_startup_cost_ceiling_reddens_when_it_loses_its_class_or_control(
    tmp_path: Path, stripped: str
) -> None:
    """AC16's RED, one case per token, against a scratch copy -- a guard over a
    comment block is worth exactly the proof that it notices a missing line."""
    original = IMPORT_BOUNDARIES.read_text()
    value, block = ceiling_block(original, PDF68_CEILING)
    assert stripped in block, (
        f"{stripped!r} is not in the live block, so removing it proves nothing"
    )

    kept = [line for line in block.splitlines() if stripped not in line]
    scratch = tmp_path / "planted.py"
    scratch.write_text("\n".join(kept) + f"\n{PDF68_CEILING}: Final = {value}\n")

    _, damaged = ceiling_block(scratch.read_text(), PDF68_CEILING)
    assert [token for token in PDF68_DERIVATION_TOKENS if token not in damaged], (
        f"stripping every line mentioning {stripped!r} left a block the guard still "
        "accepts; the guard is not reading what it claims to read"
    )


#: PDF-86 D4, and it is the SAME shape two constants up for the same reason.
#:
#: `STARTUP_COST_RATIO_CEILING_PER_MILLE` is `1.25x` the loaded p95 of a
#: statistic measured in ONE cell of an EIGHT-cell matrix, and the arm asserted
#: it in all eight. `EVIDENCE_TOKENS` above already REQUIRES every ceiling block
#: to write down its `HOST` and its `INTERPRETER` -- and nothing in this product
#: has ever asserted that the run MATCHES them, which is the whole finding in
#: one coordinate pair. PDF-86's remedy leaves the ceiling's value, estimator,
#: quorum and landed block untouched and gives it a DECLARED DOMAIN: a registry
#: of the cells it was actually measured in, with a third verdict that REDS on a
#: condition nobody has either measured or declared.
#:
#: That registry is itself a frozen record, so it carries its own derivation
#: block and this pair asserts the two tokens that make it checkable: CONDITION
#: (what the registry is keyed on and which cells are in it) and UNMEASURED
#: (which cells are declared absent, and why). `PDF42_DERIVATION_TOKENS` is
#: AGAIN not extended, for the reason the comment above it already gives about
#: CLASS/CONTROL: that tuple is asserted over every member of `PDF42_CEILINGS`,
#: so appending to it reddens three landed constants whose blocks predate the
#: new tokens, and the next step from there is editing a landed derivation block
#: to accommodate a guard. This is that trap's THIRD instance and the ruling is
#: the one already written down beside its second.
PDF86_REGISTRY: Final = "STARTUP_COST_CALIBRATED_CONDITIONS"
PDF86_REGISTRY_TOKENS: Final = ("CONDITION", "UNMEASURED")


def test_the_startup_condition_registry_carries_its_derivation() -> None:
    """PDF-86 AC10. The registry that decides WHERE a frozen ceiling is asserted
    is itself licensed only by naming what it is keyed on and what it declares
    absent.

    A domain with no recorded conditions is a domain nobody can audit, and a
    declaration of ignorance with no statement of what is unmeasured is just a
    shorter way of not asserting something.
    """
    value, block = ceiling_block(IMPORT_BOUNDARIES.read_text(), PDF86_REGISTRY)
    assert value > 0, f"{PDF86_REGISTRY} records no calibrated condition at all"

    missing = [token for token in PDF86_REGISTRY_TOKENS if token not in block]
    assert missing == [], (
        f"{PDF86_REGISTRY}'s derivation block omits {missing}. A registry that decides which "
        "cells a frozen ceiling is asserted in is licensed by naming what it is keyed on "
        "(CONDITION) and which cells it declares it has never measured (UNMEASURED); "
        "without both, the domain is indistinguishable from one drawn around whatever was "
        "red that week."
    )
    absent = [token for token in EVIDENCE_TOKENS if token not in block]
    assert absent == [], (
        f"{PDF86_REGISTRY} = {value} but its block omits {absent}. The registry's own "
        "members are measurements, and a measurement with no host, interpreter, date or "
        "commit beside it is the exact defect PDF-86 exists to close, one level up."
    )


@pytest.mark.parametrize("stripped", PDF86_REGISTRY_TOKENS)
def test_the_startup_condition_registry_reddens_when_it_loses_a_token(
    tmp_path: Path, stripped: str
) -> None:
    """AC10's RED, one case per token, against a scratch copy -- a guard over a
    comment block is worth exactly the proof that it notices a missing line."""
    original = IMPORT_BOUNDARIES.read_text()
    value, block = ceiling_block(original, PDF86_REGISTRY)
    assert stripped in block, (
        f"{stripped!r} is not in the live block, so removing it proves nothing"
    )

    kept = [line for line in block.splitlines() if stripped not in line]
    scratch = tmp_path / "planted_registry.py"
    scratch.write_text("\n".join(kept) + f"\n{PDF86_REGISTRY}: Final = {value}\n")

    _, damaged = ceiling_block(scratch.read_text(), PDF86_REGISTRY)
    assert [token for token in PDF86_REGISTRY_TOKENS if token not in damaged], (
        f"stripping every line mentioning {stripped!r} left a block the guard still "
        "accepts; the guard is not reading what it claims to read"
    )


def help_imports_fields(text: str) -> list[str]:
    """Every field DECLARED on `HelpImports`, derived by parsing the class."""
    for node in ast.parse(text).body:
        if isinstance(node, ast.ClassDef) and node.name == "HelpImports":
            return [
                item.target.id
                for item in node.body
                if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name)
            ]
    raise AssertionError("`HelpImports` is not defined in " + IMPORT_BOUNDARIES.name)


def fields_read_by_section_six_tests(text: str) -> set[str]:
    """Every attribute name read inside a `test_*` function in Section 6.

    Deliberately restricted to TEST bodies rather than to the whole section: a
    field consumed only by a fixture is plumbing, and plumbing is precisely
    what `floor_self_us` was. The proposition is that some ASSERTION depends on
    the quantity, so that removing it from the census breaks something.
    """
    start, end = section_span(text, SECTION_SIX_BANNER)
    read: set[str] = set()
    for node in ast.parse(text).body:
        if (
            isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and node.name.startswith("test_")
            and start <= node.lineno < end
        ):
            for child in ast.walk(node):
                if isinstance(child, ast.Attribute):
                    read.add(child.attr)
    return read


def test_every_help_imports_field_is_read_by_a_section_six_assertion() -> None:
    """PDF-68 D8/AC15. Forbid the SHAPE, not merely the instance.

    `PDF-55` shipped `HelpImports.floor_self_us` -- collected on the wire,
    populated on every census, and at `7e36649` read by NOTHING: `git grep`
    returned the declaration and a changelog sentence. The quantity had been
    moved from being discarded inside a function to being discarded inside a
    NamedTuple, and no guard could tell.

    That is `R-05`'s lesson one file over -- *the defect was a shape; forbid the
    shape, do not merely correct the instance* -- and it is why this arm exists
    rather than a one-line deletion. The next carrier quantity cannot go dark
    the same way.
    """
    text = IMPORT_BOUNDARIES.read_text()
    declared = help_imports_fields(text)
    assert declared, "`HelpImports` declares no fields; the derivation broke"

    read = fields_read_by_section_six_tests(text)
    unread = [name for name in declared if name not in read]
    assert unread == [], (
        f"`HelpImports` field(s) declared and populated but read by no assertion in "
        f"Section 6: {unread}. A census quantity nobody asserts on is a subprocess "
        "paid for on every CI leg and spent on nothing -- either consume it or remove "
        "it. (This is the `floor_self_us` shape, which is why this guard exists.)"
    )


def test_an_unread_help_imports_field_reddens_the_liveness_guard(tmp_path: Path) -> None:
    """AC15's RED. A field added to `HelpImports` that no Section-6 assertion
    reads must fail NAMING it -- against a scratch copy, never the real file."""
    text = IMPORT_BOUNDARIES.read_text()
    planted = text.replace(
        "    in_run_floor_self_us: int\n",
        "    in_run_floor_self_us: int\n    a_field_nobody_reads: int\n",
        1,
    )
    assert planted != text, "the plant anchor moved; this red is not planting anything"
    scratch = tmp_path / "planted_help_imports.py"
    scratch.write_text(planted)

    declared = help_imports_fields(scratch.read_text())
    assert "a_field_nobody_reads" in declared
    read = fields_read_by_section_six_tests(scratch.read_text())
    assert "a_field_nobody_reads" not in read, (
        "the planted field is somehow read; the plant is not a plant"
    )


@pytest.mark.parametrize("stripped", EVIDENCE_TOKENS + DISTRIBUTION_TOKENS)
def test_a_ceiling_whose_block_loses_a_field_reddens(tmp_path: Path, stripped: str) -> None:
    """AC7's RED, one case per required field, against a scratch copy.

    A guard over a comment block is worth exactly as much as the proof that it
    notices a missing line, and "it would notice" is the kind of claim this file
    exists to stop accepting.
    """
    original = IMPORT_BOUNDARIES.read_text()
    _, block = ceiling_block(original, "MODULE_SELF_RATIO_CEILING_PER_MILLE")
    assert stripped in block, (
        f"{stripped!r} is not in the live block, so removing it proves nothing"
    )

    kept = [line for line in block.splitlines() if stripped not in line]
    scratch = tmp_path / "planted.py"
    scratch.write_text("\n".join(kept) + "\nMODULE_SELF_RATIO_CEILING_PER_MILLE: Final = 470\n")

    _, damaged = ceiling_block(scratch.read_text(), "MODULE_SELF_RATIO_CEILING_PER_MILLE")
    required = EVIDENCE_TOKENS + DISTRIBUTION_TOKENS + PDF42_DERIVATION_TOKENS
    assert [token for token in required if token not in damaged], (
        f"stripping every line mentioning {stripped!r} left a block the guard still accepts; "
        "the guard is not reading what it claims to read"
    )


# --------------------------------------------------------------------------- #
# PDF-117 D3 -- scripts/startup_gate.py: never trust a skip, never retry a red.
#
# The wrapper is driven against SYNTHESIZED JUnit receipts with the pytest
# subprocess and the sleep injected, so every arm runs in milliseconds. What
# each arm protects: a load-skip that exits 0 (E5: bare `pytest -n 0` is green
# with `1 skipped` on a regression), a red that is retried until green, and a
# misconfiguration that is waited on as though it were load.
# --------------------------------------------------------------------------- #

import startup_gate  # noqa: E402

_NODE_NAME: Final = "test_help_stays_within_the_startup_budget"


def _receipt(body: str, name: str = _NODE_NAME) -> str:
    return (
        '<?xml version="1.0"?><testsuites><testsuite name="pytest" tests="1">'
        f'<testcase classname="tests.test_cli_spine" name="{name}" time="1.0">{body}</testcase>'
        "</testsuite></testsuites>"
    )


_PASSED: Final = _receipt(
    "<system-out>noise\nSTARTUP-READING fastest_ms=150.0 budget_ms=375.0 loadavg=0.10\n"
    "</system-out>"
)
_FAILED: Final = _receipt(
    '<failure message="AssertionError: fastest --help was 878 ms of 375.0 ms">x</failure>'
)
_LOAD_SKIP: Final = _receipt(
    '<skipped type="pytest.skip" message="host not quiet: loadavg(1m) 14.93 against the 1.00 '
    'ceiling (4 cpus).">s</skipped>'
)
_XDIST_SKIP: Final = _receipt(
    '<skipped type="pytest.skip" message="parallel session: this is xdist worker gw0 of 4.">s'
    "</skipped>"
)


class _Driver:
    """Feeds receipts in order and counts invocations, sleeps and output."""

    def __init__(self, *receipts: str | None) -> None:
        self.receipts = list(receipts)
        self.runs = 0
        self.sleeps: list[float] = []
        self.lines: list[str] = []

    def run(self) -> str | None:
        self.runs += 1
        return self.receipts[min(self.runs, len(self.receipts)) - 1]

    def go(self) -> int:
        return startup_gate.gate(
            run=self.run, sleep=self.sleeps.append, emit=self.lines.append, loadavg=lambda: 9.0
        )


def test_startup_gate_pass_exits_zero_and_prints_the_reading() -> None:
    driver = _Driver(_PASSED)
    assert driver.go() == 0
    assert driver.lines[0] == "startup-latency: MEASURED"
    assert driver.lines[1].startswith("STARTUP-READING fastest_ms=150.0")
    assert driver.runs == 1


def test_startup_gate_failure_exits_one_after_exactly_one_invocation() -> None:
    driver = _Driver(_FAILED, _PASSED)
    assert driver.go() == 1
    assert driver.runs == 1, "a red is a verdict and must never be retried"
    assert driver.sleeps == []
    assert driver.lines[0].startswith("startup-latency: BUDGET EXCEEDED")
    assert "fastest --help was 878 ms of 375.0 ms" in driver.lines[0]


def test_startup_gate_load_skip_seven_times_is_abstained_not_green() -> None:
    driver = _Driver(_LOAD_SKIP)
    assert driver.go() == 1
    assert driver.runs == startup_gate.MAX_ATTEMPTS == 7
    assert len(driver.sleeps) == 6
    assert all(slept == startup_gate.SETTLE_SECONDS for slept in driver.sleeps)
    assert driver.lines[-1].startswith("startup-latency: ABSTAINED -- not measured:")
    waits = [line for line in driver.lines if "waiting for a quiet host" in line]
    assert len(waits) == 6 and "attempt 1/7" in waits[0] and "loadavg 9.00" in waits[0]


def test_startup_gate_load_skip_then_pass_exits_zero() -> None:
    driver = _Driver(_LOAD_SKIP, _LOAD_SKIP, _PASSED)
    assert driver.go() == 0
    assert driver.runs == 3
    assert "startup-latency: MEASURED" in driver.lines


def test_startup_gate_xdist_skip_is_misconfiguration_after_one_invocation() -> None:
    driver = _Driver(_XDIST_SKIP, _PASSED)
    assert driver.go() == 1
    assert driver.runs == 1
    assert driver.lines[0].startswith("startup-latency: ABSTAINED -- misconfigured:")


@pytest.mark.parametrize(
    "receipt",
    [None, "<not xml", _receipt("", name="test_something_else"), "<testsuites/>"],
    ids=["no-file", "unparseable", "wrong-node", "empty"],
)
def test_startup_gate_zero_matching_testcases_is_not_collected(receipt: str | None) -> None:
    driver = _Driver(receipt)
    assert driver.go() == 1
    assert driver.runs == 1
    assert driver.lines[0].startswith("startup-latency: NOT COLLECTED")


def test_startup_gate_load_prefix_opens_the_load_branch_of_the_abstention() -> None:
    """The contract between two files: the wrapper waits only on a skip whose reason
    opens with `LOAD_ABSTENTION_PREFIX`, so the test's load branch must open with it."""
    tree = ast.parse(CLI_SPINE.read_text())
    function = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "startup_gate_abstention_reason"
    )
    openers = [
        node.values[0].value
        for node in ast.walk(function)
        if isinstance(node, ast.JoinedStr)
        and node.values
        and isinstance(node.values[0], ast.Constant)
        and isinstance(node.values[0].value, str)
    ]
    assert any(opener.startswith(startup_gate.LOAD_ABSTENTION_PREFIX) for opener in openers), (
        f"no reason in startup_gate_abstention_reason() opens with "
        f"{startup_gate.LOAD_ABSTENTION_PREFIX!r}; the wrapper would read the load skip as "
        f"misconfiguration. Openers found: {openers!r}"
    )
