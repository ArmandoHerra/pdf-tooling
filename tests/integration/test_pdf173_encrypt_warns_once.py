"""PDF-173 -- ``encrypt`` warns once per password file, and advises only before a write.

Two stderr papercuts, one spec (``B-573`` / ledger ``5ed75116f5`` and ``B-574`` /
ledger ``78a954c92f``):

1. One password file passed to both ``--user-password-file`` and
   ``--owner-password-file`` printed its ``readable by group or other`` (and, for a
   two-line file, ``more than one line``) notice twice. The notices describe the
   FILE, so they now print once per ``Path.resolve()`` per invocation, naming the
   spelling of the slot that reads first (the owner's).
2. The ``no permissions granted (deny by default); pass --allow all ...`` advice was
   logged before ``encrypt_run`` was called, so it also preceded every refusal
   (rc 5, 1, 6), in the real run and in ``--dry-run``. It now speaks through
   ``on_proceed``, at the point where the plan has cleared every refusal tier.

Every assertion compares a WHOLE list of the product's own stderr lines with ``==``
(never ``in``), so the operand-pin sweep stays at its registered ceiling. Every cell
is a subprocess through ``run_cli`` with stdin closed, a fresh cell directory and
relative operands. The third-party logger text is never asserted.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import pytest

TESTS_DIR = Path(__file__).resolve().parents[1]
if str(TESTS_DIR) not in sys.path:  # pragma: no cover - import plumbing
    sys.path.insert(0, str(TESTS_DIR))

from integration.test_cross_filesystem import (  # noqa: E402
    LADDER_MESSAGE,
    find_second_filesystem,
)
from pdf_tooling.cli.password import plan_password  # noqa: E402
from registry import run_cli  # noqa: E402

ADVICE: Final[str] = (
    "WARNING: no permissions granted (deny by default); pass --allow all to grant "
    "everything. Permission bits are advisory: only cooperating readers honour them, "
    "and accessibility is always granted whatever is requested"
)
DEGRADED_PREFIX: Final[str] = "warning: atomicity degraded: "
ONE_LINE: Final[str] = "pw\n"
TWO_LINES: Final[str] = "pw\nsecond\n"
ALREADY_ENCRYPTED_ERROR: Final[str] = (
    "error: this document is already encrypted; run 'pdftooling decrypt' first (E.pdf)"
)


def mode_line(spelling: str) -> str:
    return f"WARNING: {spelling}: readable by group or other (mode 644); run 'chmod 600 {spelling}'"


def multi_line(spelling: str) -> str:
    return f"WARNING: {spelling}: more than one line; using the first"


def product_lines(stderr: str) -> list[str]:
    """The product's own stderr lines: ``WARNING: ``, ``warning: `` and ``error: ``."""
    return [
        line
        for line in stderr.splitlines()
        if line.startswith(("WARNING: ", "warning: ", "error: "))
    ]


def _env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("PDF_TOOLING_")}


def _write_pw(directory: Path, name: str, body: str, mode: int) -> Path:
    path = directory / name
    path.write_text(body)
    path.chmod(mode)
    return path


@dataclass(frozen=True)
class Fixtures:
    root: Path

    def new_cell(self, tmp_path: Path, name: str) -> Path:
        # Output names must never case-fold onto a fixture (macOS: out.pdf vs E.pdf is fine,
        # e.pdf vs E.pdf is the SAME file there).
        cell = tmp_path / name
        cell.mkdir()
        for fixture in ("P.pdf", "E.pdf", "T.pdf"):
            shutil.copy(self.root / fixture, cell / fixture)
        shutil.copy(self.root / "P.pdf", cell / "existing.pdf")
        _write_pw(cell, "o.txt", ONE_LINE, 0o600)
        return cell


def _drive(cell: Path, *args: str) -> tuple[int, list[str], str, Any]:
    result = run_cli(*args, cwd=cell, env=_env(), stdin=None)
    try:
        envelope = json.loads(result.stdout) if result.stdout.strip() else None
    except json.JSONDecodeError:
        envelope = None
    return result.returncode, product_lines(result.stderr), result.stdout, envelope


@pytest.fixture(scope="module")
def fixtures(tmp_path_factory: pytest.TempPathFactory) -> Fixtures:
    root = tmp_path_factory.mktemp("pdf173-fixtures")
    (root / "a.txt").write_text("hello\n")
    created = run_cli("create", "a.txt", "-O", "P.pdf", "-o", "json", cwd=root, env=_env())
    assert created.returncode == 0, created.stderr
    _write_pw(root, "o.txt", ONE_LINE, 0o600)
    encrypted = run_cli(
        "-o",
        "json",
        "encrypt",
        "P.pdf",
        "--owner-password-file",
        "o.txt",
        "-O",
        "E.pdf",
        "--allow",
        "all",
        cwd=root,
        env=_env(),
    )
    assert encrypted.returncode == 0, encrypted.stderr
    data = (root / "P.pdf").read_bytes()
    (root / "T.pdf").write_bytes(data[: len(data) // 2])
    return Fixtures(root)


def _both(pw: str = "pw.txt", user: str | None = None) -> list[str]:
    return [
        "--user-password-file",
        user if user is not None else pw,
        "--owner-password-file",
        pw,
    ]


# --------------------------------------------------------------------------- #
# AC1 -- one file in both slots warns once
# --------------------------------------------------------------------------- #

AC1_CELLS: Final[dict[str, tuple[str, str, list[str]]]] = {
    "same": (ONE_LINE, "json", [mode_line("pw.txt")]),
    "dot-alias": (ONE_LINE, "json", [mode_line("pw.txt")]),
    "symlink-alias": (ONE_LINE, "json", [mode_line("pw.txt")]),
    "multi-line": (TWO_LINES, "json", [mode_line("pw.txt"), multi_line("pw.txt")]),
    "table": (ONE_LINE, "table", [mode_line("pw.txt")]),
}


@pytest.mark.parametrize("cell_name", list(AC1_CELLS))
def test_ac1_one_file_in_both_slots_warns_once(
    cell_name: str, fixtures: Fixtures, tmp_path: Path
) -> None:
    body, output_format, notices = AC1_CELLS[cell_name]
    cell = fixtures.new_cell(tmp_path, "c")
    _write_pw(cell, "pw.txt", body, 0o644)
    user = "pw.txt"
    if cell_name == "dot-alias":
        user = "./pw.txt"
    if cell_name == "symlink-alias":
        (cell / "link.txt").symlink_to("pw.txt")
        user = "link.txt"
    # The owner slot reads first, so its spelling is the one that survives.
    rc, lines, _, _ = _drive(
        cell,
        "-o",
        output_format,
        "encrypt",
        "P.pdf",
        "--user-password-file",
        user,
        "--owner-password-file",
        "pw.txt",
        "-O",
        "out.pdf",
    )
    assert rc == 0
    assert lines == [ADVICE, *notices]


# --------------------------------------------------------------------------- #
# AC2 -- each distinct file still warns
# --------------------------------------------------------------------------- #


def _ac2_two_loose(fixtures: Fixtures, tmp_path: Path) -> None:
    cell = fixtures.new_cell(tmp_path, "c")
    _write_pw(cell, "o.txt", ONE_LINE, 0o644)
    _write_pw(cell, "u.txt", ONE_LINE, 0o644)
    rc, lines, _, _ = _drive(
        cell,
        "-o",
        "json",
        "encrypt",
        "P.pdf",
        "--owner-password-file",
        "o.txt",
        "--user-password-file",
        "u.txt",
        "-O",
        "out.pdf",
    )
    assert rc == 0
    assert lines == [ADVICE, mode_line("o.txt"), mode_line("u.txt")]


def _ac2_single_cells(cell_name: str, fixtures: Fixtures, tmp_path: Path) -> None:
    cell = fixtures.new_cell(tmp_path, "c")
    argv = ["-o", "json", "encrypt", "P.pdf", "--owner-password-file", "o.txt", "-O", "out.pdf"]
    expected: list[str] = [ADVICE]
    if cell_name == "loose-and-tight":
        _write_pw(cell, "o.txt", ONE_LINE, 0o644)
        _write_pw(cell, "u.txt", ONE_LINE, 0o600)
        argv += ["--user-password-file", "u.txt"]
        expected += [mode_line("o.txt")]
    elif cell_name == "owner-only":
        _write_pw(cell, "o.txt", ONE_LINE, 0o644)
        expected += [mode_line("o.txt")]
    else:
        _write_pw(cell, "pw.txt", ONE_LINE, 0o600)
        argv = ["-o", "json", "encrypt", "P.pdf", *_both("pw.txt"), "-O", "out.pdf"]
    rc, lines, _, _ = _drive(cell, *argv)
    assert rc == 0
    assert lines == expected


def _ac2_other_verbs(verb: str, fixtures: Fixtures, tmp_path: Path) -> None:
    """Single-slot verbs pass no notice set and stay byte-identical: one notice."""
    cell = fixtures.new_cell(tmp_path, "c")
    _write_pw(cell, "pw.txt", ONE_LINE, 0o644)
    argv = ["-o", "json", verb, "E.pdf", "--password-file", "pw.txt"]
    if verb == "decrypt":
        argv += ["-O", "d.pdf"]
    rc, lines, _, _ = _drive(cell, *argv)
    assert rc == 0
    assert lines == [mode_line("pw.txt")]


def _plan_file(path: Path, slot: str, file_notices: set[Path] | None) -> Any:
    return plan_password(
        slot=slot,
        flag="--password-file",
        value=str(path),
        env_names=(),
        prompt="Password: ",
        file_notices=file_notices,
    )


def _ac2_in_process(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = _write_pw(tmp_path, "loose.txt", ONE_LINE, 0o644)

    def mode_records(notices: set[Path] | None) -> list[str]:
        caplog.clear()
        with caplog.at_level("WARNING", logger="pdf_tooling.cli.password"):
            for slot in ("owner", "user"):
                _plan_file(path, slot, notices).read()
        return [r.getMessage() for r in caplog.records if "readable by group" in r.getMessage()]

    assert len(mode_records(set())) == 1
    assert len(mode_records(None)) == 2


@pytest.mark.parametrize(
    "cell_name",
    [
        "two-loose",
        "loose-and-tight",
        "owner-only",
        "tight",
        "decrypt",
        "permissions",
        "in-process",
    ],
)
def test_ac2_each_distinct_file_still_warns(
    cell_name: str,
    fixtures: Fixtures,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    if cell_name == "two-loose":
        _ac2_two_loose(fixtures, tmp_path)
    elif cell_name in ("loose-and-tight", "owner-only", "tight"):
        _ac2_single_cells(cell_name, fixtures, tmp_path)
    elif cell_name in ("decrypt", "permissions"):
        _ac2_other_verbs(cell_name, fixtures, tmp_path)
    else:
        _ac2_in_process(tmp_path, caplog)


# --------------------------------------------------------------------------- #
# AC3 -- a dry run reads no password file (GR-002 pair)
# --------------------------------------------------------------------------- #

AC3_CELLS: Final[dict[str, tuple[str, bool, list[str]]]] = {
    "same": (ONE_LINE, True, [mode_line("pw.txt")]),
    "two-loose": (ONE_LINE, False, [mode_line("o2.txt"), mode_line("u2.txt")]),
    "multi-line": (TWO_LINES, True, [mode_line("pw.txt"), multi_line("pw.txt")]),
}


@pytest.mark.parametrize("cell_name", list(AC3_CELLS))
def test_ac3_dry_run_reads_no_password_file(
    cell_name: str, fixtures: Fixtures, tmp_path: Path
) -> None:
    body, same_file, real_notices = AC3_CELLS[cell_name]
    owner, user = ("pw.txt", "pw.txt") if same_file else ("o2.txt", "u2.txt")

    def build(name: str) -> Path:
        cell = fixtures.new_cell(tmp_path, name)
        for name_ in {owner, user}:
            _write_pw(cell, name_, body, 0o644)
        return cell

    argv = [
        "-o",
        "json",
        "encrypt",
        "P.pdf",
        "--owner-password-file",
        owner,
        "--user-password-file",
        user,
        "-O",
        "out.pdf",
    ]
    dry_rc, dry_lines, _, _ = _drive(build("dry"), "--dry-run", *argv)
    real_rc, real_lines, _, _ = _drive(build("real"), *argv)
    assert (dry_rc, real_rc) == (0, 0)
    assert dry_lines == [ADVICE]
    assert real_lines == [ADVICE, *real_notices]


# --------------------------------------------------------------------------- #
# AC4 -- the advice dry/real matrix
# --------------------------------------------------------------------------- #

OWNER: Final[list[str]] = ["--owner-password-file", "o.txt"]


@dataclass(frozen=True)
class AdviceCell:
    argv: list[str]
    rc: int
    dry_outcome: str  # planned_refusal, or "planned"
    real_outcome: str  # error.kind, or "written"
    advice: int


AC4_CELLS: Final[dict[int, AdviceCell]] = {
    1: AdviceCell(["P.pdf", *OWNER, "-O", "new.pdf"], 0, "planned", "written", 1),
    2: AdviceCell(["P.pdf", *OWNER, "-O", "new.pdf", "--allow", "all"], 0, "planned", "written", 0),
    3: AdviceCell(
        ["P.pdf", *OWNER, "-O", "new.pdf", "--allow", "print"], 0, "planned", "written", 0
    ),
    4: AdviceCell(["E.pdf", "--in-place", *OWNER], 5, "RefusedError", "refused", 0),
    5: AdviceCell(["E.pdf", "--in-place", "-y", *OWNER], 5, "RefusedError", "refused", 0),
    6: AdviceCell(["E.pdf", *OWNER, "-O", "new.pdf"], 5, "RefusedError", "refused", 0),
    7: AdviceCell(["P.pdf", *OWNER, "-O", "existing.pdf"], 5, "TargetExistsError", "refused", 0),
    8: AdviceCell(["P.pdf", "--in-place", *OWNER], 5, "RefusedError", "refused", 0),
    9: AdviceCell(
        ["P.pdf", "-O", "ro/new.pdf", *OWNER], 1, "DestinationUnwritableError", "failure", 0
    ),
    10: AdviceCell(["P.pdf", "-O", "new.pdf"], 6, "AuthError", "auth", 0),
    11: AdviceCell(
        ["P.pdf", "--user-password-file", "o.txt", "-O", "new.pdf"], 2, "usage", "usage", 0
    ),
    12: AdviceCell(["P.pdf", *OWNER, "--allow", "bogus", "-O", "new.pdf"], 2, "usage", "usage", 0),
    13: AdviceCell(["T.pdf", *OWNER, "-O", "new.pdf"], 1, "failure", "failure", 0),
    14: AdviceCell(["P.pdf", "--in-place", "-y", *OWNER], 0, "planned", "written", 1),
    15: AdviceCell(["P.pdf", "--in-place", "--no-backup", *OWNER], 0, "planned", "written", 1),
    16: AdviceCell(["P.pdf", *OWNER, "-O", "existing.pdf", "-f"], 0, "planned", "written", 1),
}


def _outcome(envelope: Any, *, dry: bool) -> str:
    assert isinstance(envelope, dict)
    if "error" in envelope:
        return str(envelope["error"]["kind"])
    item = envelope["items"][0]
    if dry:
        planned = item["detail"].get("planned_refusal")
        return str(planned) if planned is not None else "planned"
    return "written" if item["ok"] else "item-failed"


@pytest.mark.parametrize("number", list(AC4_CELLS))
def test_ac4_allow_advice_dry_real_matrix(number: int, fixtures: Fixtures, tmp_path: Path) -> None:
    cell_spec = AC4_CELLS[number]
    results = {}
    for mode, flags in (("dry", ["--dry-run"]), ("real", [])):
        cell = fixtures.new_cell(tmp_path, mode)
        (cell / "ro").mkdir()
        (cell / "ro").chmod(0o555)
        try:
            rc, lines, _, envelope = _drive(cell, *flags, "-o", "json", "encrypt", *cell_spec.argv)
        finally:
            (cell / "ro").chmod(0o755)
        results[mode] = (rc, lines.count(ADVICE), _outcome(envelope, dry=mode == "dry"))
    # The dry arm of a hard failure (cells 13) has no item: its outcome is the error kind.
    assert results == {
        "dry": (cell_spec.rc, cell_spec.advice, cell_spec.dry_outcome),
        "real": (cell_spec.rc, cell_spec.advice, cell_spec.real_outcome),
    }


# --------------------------------------------------------------------------- #
# AC5 -- the advice stays the first line
# --------------------------------------------------------------------------- #


def _ac5_same_device(fixtures: Fixtures, tmp_path: Path) -> None:
    def run(mode_flags: list[str], name: str) -> list[str]:
        cell = fixtures.new_cell(tmp_path, name)
        _write_pw(cell, "pw.txt", ONE_LINE, 0o644)
        rc, lines, _, _ = _drive(
            cell, *mode_flags, "-o", "json", "encrypt", "P.pdf", *_both(), "-O", "new.pdf"
        )
        assert rc == 0
        return lines

    assert run([], "real") == [ADVICE, mode_line("pw.txt")]
    assert run(["--dry-run"], "dry") == [ADVICE]


@pytest.fixture
def second_device_dir(tmp_path: Path) -> Iterator[Path]:
    found = find_second_filesystem(tmp_path)
    if found is None:
        if sys.platform == "linux":
            pytest.fail(LADDER_MESSAGE)
        pytest.skip(LADDER_MESSAGE)
    directory, _ = found
    workspace = Path(tempfile.mkdtemp(dir=directory, prefix="pdf173-xdev-"))
    try:
        yield workspace
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def _ac5_cross_device(fixtures: Fixtures, tmp_path: Path, second_device_dir: Path) -> None:
    assert os.stat(second_device_dir).st_dev != os.stat(tmp_path).st_dev

    def run(mode_flags: list[str], name: str) -> list[str]:
        cell = fixtures.new_cell(tmp_path, name)
        _write_pw(cell, "pw.txt", ONE_LINE, 0o644)
        (cell / "L").symlink_to(second_device_dir)
        rc, lines, _, _ = _drive(
            cell, *mode_flags, "-o", "json", "encrypt", "P.pdf", *_both(), "-O", f"L/{name}.pdf"
        )
        assert rc == 0
        return lines

    real = run([], "real")
    assert [real[0], real[1]] == [ADVICE, mode_line("pw.txt")]
    assert len(real) == 3
    assert real[2].startswith(DEGRADED_PREFIX)
    dry = run(["--dry-run"], "dry")
    assert dry[0] == ADVICE
    assert len(dry) == 2
    assert dry[1].startswith(DEGRADED_PREFIX)


@pytest.mark.parametrize("cell_name", ["same-device", "cross-device"])
def test_ac5_advice_is_the_first_line(
    cell_name: str, fixtures: Fixtures, tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    if cell_name == "same-device":
        _ac5_same_device(fixtures, tmp_path)
    else:
        _ac5_cross_device(fixtures, tmp_path, request.getfixturevalue("second_device_dir"))


# --------------------------------------------------------------------------- #
# AC7 -- -q and -o table keep their conventions
# --------------------------------------------------------------------------- #


def _ac7_quiet_ok(fixtures: Fixtures, tmp_path: Path) -> None:
    cell = fixtures.new_cell(tmp_path, "c")
    rc, lines, _, _ = _drive(cell, "-q", "-o", "json", "encrypt", *AC4_CELLS[1].argv)
    assert rc == 0
    assert [line for line in lines if line.startswith("WARNING: ")] == []


def _ac7_quiet_refused(fixtures: Fixtures, tmp_path: Path) -> None:
    cell = fixtures.new_cell(tmp_path, "c")
    rc, lines, _, _ = _drive(cell, "-q", "-o", "json", "encrypt", *AC4_CELLS[4].argv)
    assert rc == 5
    assert [line for line in lines if line.startswith("WARNING: ")] == []


def _ac7_table_ok(fixtures: Fixtures, tmp_path: Path) -> None:
    cell = fixtures.new_cell(tmp_path, "c")
    rc, lines, _, _ = _drive(cell, "-o", "table", "encrypt", *AC4_CELLS[1].argv)
    assert rc == 0
    assert lines == [ADVICE]


def _ac7_table_refused(fixtures: Fixtures, tmp_path: Path) -> None:
    cell = fixtures.new_cell(tmp_path, "c")
    rc, lines, stdout, _ = _drive(cell, "-o", "table", "encrypt", *AC4_CELLS[4].argv)
    assert rc == 5
    assert stdout == ""
    assert lines == [ALREADY_ENCRYPTED_ERROR]


@pytest.mark.parametrize("cell_name", ["quiet-ok", "quiet-refused", "table-ok", "table-refused"])
def test_ac7_quiet_and_table(cell_name: str, fixtures: Fixtures, tmp_path: Path) -> None:
    {
        "quiet-ok": _ac7_quiet_ok,
        "quiet-refused": _ac7_quiet_refused,
        "table-ok": _ac7_table_ok,
        "table-refused": _ac7_table_refused,
    }[cell_name](fixtures, tmp_path)


# --------------------------------------------------------------------------- #
# AC10 -- one file reached through a symlinked parent warns once
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("cell_name", ["link-operand", "cwd-through-link"])
def test_ac10_symlinked_parent_warns_once(
    cell_name: str, fixtures: Fixtures, tmp_path: Path
) -> None:
    real = tmp_path / "real"
    real.mkdir()
    _write_pw(real, "pw.txt", ONE_LINE, 0o644)
    shutil.copy(fixtures.root / "P.pdf", real / "P.pdf")
    link = tmp_path / "lnk"
    link.symlink_to(real, target_is_directory=True)
    assert link.is_symlink()
    assert (link / "pw.txt").resolve() == (real / "pw.txt").resolve()

    if cell_name == "link-operand":
        rc, lines, _, _ = _drive(
            tmp_path,
            "-o",
            "json",
            "encrypt",
            "real/P.pdf",
            "--owner-password-file",
            "real/pw.txt",
            "--user-password-file",
            "lnk/pw.txt",
            "-O",
            "out.pdf",
        )
        assert rc == 0
        assert lines == [ADVICE, mode_line("real/pw.txt")]
    else:
        rc, lines, _, _ = _drive(
            link,
            "-o",
            "json",
            "encrypt",
            "P.pdf",
            "--owner-password-file",
            "pw.txt",
            "--user-password-file",
            str(real / "pw.txt"),
            "-O",
            "out.pdf",
        )
        assert rc == 0
        # The absolute spelling is a host value and is never asserted on its own:
        # only the count of mode lines and the surviving (owner's) line.
        mode_lines = [line for line in lines if "readable by group or other" in line]
        assert mode_lines == [mode_line("pw.txt")]
