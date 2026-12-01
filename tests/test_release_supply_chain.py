"""Release-build supply-chain criteria -- PDF-178 (B-579, B-580).

Pins three things a later edit could silently undo:

* the release `build` job pins its build backend at JOB level and restores no
  cache (S1-S3), and that pin equals the demo image's (S4);
* `dependabot.yml` keeps its cited record that `cooldown` never gates a security
  update (S5) -- a check that the record EXISTS, not that it is true;
* `scripts/assert_artifacts.py::check_build_backend` reads a wheel's `Generator:`
  back against the pin (U1-U4).

Offline, stdlib + yaml. Every file is read, and `assert_artifacts.py` is loaded,
INSIDE each test body: on a tree that has none of the PDF-178 files an arm fails
by assertion with a clear message instead of erroring at import or collection.
`REPO_ROOT` is re-derived here and nothing is imported from another test module.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import ModuleType
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
RELEASE_YML = REPO_ROOT / ".github" / "workflows" / "release.yml"
DEPENDABOT_YML = REPO_ROOT / ".github" / "dependabot.yml"
CONSTRAINTS = REPO_ROOT / ".github" / "build-constraints.txt"
DEMO_DOCKERFILE = REPO_ROOT / "docs" / "demo" / "Dockerfile"
PYPROJECT = REPO_ROOT / "pyproject.toml"
ASSERT_ARTIFACTS = REPO_ROOT / "scripts" / "assert_artifacts.py"

PIN_PATH = ".github/build-constraints.txt"
EXACT_PIN = re.compile(r"hatchling==(\d+)\.(\d+)\.(\d+)")


def _wheel_text(version: str) -> str:
    return f"Wheel-Version: 1.0\nGenerator: hatchling {version}\nRoot-Is-Purelib: true\n"


def _load_assert_artifacts() -> ModuleType:
    spec = importlib.util.spec_from_file_location("assert_artifacts_under_test", ASSERT_ARTIFACTS)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _check_build_backend() -> Any:
    module = _load_assert_artifacts()
    assert hasattr(module, "check_build_backend"), (
        "scripts/assert_artifacts.py has no check_build_backend: the release build "
        "cannot read its backend back from the wheel"
    )
    return module.check_build_backend


def _build_job() -> dict[str, Any]:
    assert RELEASE_YML.is_file(), f"{RELEASE_YML} is missing"
    workflow = yaml.safe_load(RELEASE_YML.read_text(encoding="utf-8"))
    job = workflow["jobs"]["build"]
    assert isinstance(job, dict)
    return job


def _constraint_requirements() -> list[str]:
    assert CONSTRAINTS.is_file(), (
        f"{PIN_PATH} does not exist: the release build backend is unpinned"
    )
    lines = (raw.split("#", 1)[0].strip() for raw in CONSTRAINTS.read_text().splitlines())
    return [line for line in lines if line]


def _the_pin() -> tuple[int, int, int]:
    requirements = _constraint_requirements()
    assert len(requirements) == 1, f"{PIN_PATH} must hold exactly one requirement: {requirements}"
    match = EXACT_PIN.fullmatch(requirements[0])
    assert match, f"{requirements[0]!r} is not an exact hatchling==X.Y.Z pin"
    major, minor, patch = (int(g) for g in match.groups())
    return major, minor, patch


def test_release_build_pins_the_backend_at_job_level() -> None:
    job = _build_job()
    env = job.get("env")
    assert isinstance(env, dict) and env.get("UV_BUILD_CONSTRAINT") == PIN_PATH, (
        f"jobs.build.env.UV_BUILD_CONSTRAINT must be {PIN_PATH!r} at job level, got {env!r}"
    )
    stepped = [
        step.get("name") or step.get("run") or step.get("uses")
        for step in job["steps"]
        if "UV_BUILD_CONSTRAINT" in (step.get("env") or {})
    ]
    assert not stepped, f"UV_BUILD_CONSTRAINT must not be set per step, found on {stepped}"

    major, minor, _patch = _the_pin()
    floors = re.findall(r'"hatchling>=(\d+)\.(\d+)"', PYPROJECT.read_text(encoding="utf-8"))
    assert len(floors) == 1, f"[build-system] hatchling floor must match once, got {floors}"
    assert (major, minor) >= tuple(int(g) for g in floors[0]), (
        f"the pin {major}.{minor} is below the [build-system] floor {floors[0]}"
    )


def test_release_build_restores_no_cache() -> None:
    steps = _build_job()["steps"]
    setup = [s for s in steps if str(s.get("uses", "")).startswith("astral-sh/setup-uv@")]
    assert len(setup) == 1, f"the build job must have exactly one setup-uv step, got {len(setup)}"
    with_ = setup[0].get("with") or {}
    assert with_.get("enable-cache") is False, (
        f"setup-uv must run with enable-cache: false (YAML boolean); with: {with_!r}"
    )
    caches = [s for s in steps if str(s.get("uses", "")).startswith("actions/cache")]
    assert not caches, f"the build job must have no actions/cache step, got {caches}"


def test_release_build_reads_the_backend_back_after_building() -> None:
    steps = _build_job()["steps"]
    builds = [i for i, s in enumerate(steps) if str(s.get("run", "")).strip() == "uv build"]
    checks = [
        i for i, s in enumerate(steps) if "scripts/assert_artifacts.py" in str(s.get("run", ""))
    ]
    assert len(builds) == 1, f"exactly one `uv build` step expected, got {builds}"
    assert len(checks) == 1, f"exactly one assert_artifacts.py step expected, got {checks}"
    assert builds[0] < checks[0], (
        f"`uv build` (step {builds[0]}) must precede the read-back ({checks[0]})"
    )


def test_release_pin_equals_the_demo_image_pin() -> None:
    assert DEMO_DOCKERFILE.is_file(), f"{DEMO_DOCKERFILE} is missing"
    in_image = re.findall(r"hatchling==[0-9.]+", DEMO_DOCKERFILE.read_text(encoding="utf-8"))
    assert len(in_image) == 1, f"docs/demo/Dockerfile must pin hatchling once, got {in_image}"
    assert _constraint_requirements() == in_image, (
        f"{_constraint_requirements()} != {in_image}: the release pin and the demo image's differ"
    )


def test_dependabot_records_that_cooldown_never_gates_a_security_update() -> None:
    text = DEPENDABOT_YML.read_text(encoding="utf-8")
    cited = '"only available for version\n# updates, not security updates"'
    assert text.count(cited) == 1, "the cited cooldown semantics are gone from dependabot.yml"
    config = yaml.safe_load(text)
    for update in config["updates"]:
        for name, group in (update.get("groups") or {}).items():
            applies = group.get("applies-to", "version-updates")
            assert applies == "version-updates", (
                f"group {name!r} applies-to {applies!r}: the recorded cooldown semantics "
                "describe version-update groups only"
            )


def test_check_build_backend_accepts_the_pinned_generator() -> None:
    check = _check_build_backend()
    assert check(_wheel_text("1.33.0"), "# c\nhatchling==1.33.0\n") == []


def test_check_build_backend_rejects_another_generator() -> None:
    problems = _check_build_backend()(_wheel_text("1.32.4"), "hatchling==1.33.0\n")
    assert problems and "hatchling 1.32.4" in problems[0], problems


def test_check_build_backend_rejects_a_loose_or_extra_pin() -> None:
    check = _check_build_backend()
    wheel = _wheel_text("1.33.0")
    assert check(wheel, "hatchling>=1.33\n")
    assert check(wheel, "hatchling==1.33.0\npluggy==1.5.0\n")
    assert check(wheel, "# only a comment\n\n")


def test_check_build_backend_rejects_a_wheel_with_no_generator() -> None:
    check = _check_build_backend()
    assert check(None, "hatchling==1.33.0\n")
    assert check("Wheel-Version: 1.0\nRoot-Is-Purelib: true\n", "hatchling==1.33.0\n")
