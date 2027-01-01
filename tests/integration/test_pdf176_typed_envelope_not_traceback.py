"""PDF-176 -- the typed envelope, not a traceback, on the image pass and the page tree.

Three raw engine exceptions walked out of the product (ledger rows ``f2d0263ac5``,
``e6fbb44cd0``, ``e2152663e5``; carrier ``B-561``). ``cli/main.py`` deliberately
re-raises a non-``PdfToolingError``, so the user got rc ``1``, empty stdout and a Python
traceback instead of the envelope the exit-code contract promises:

* **(a)** ``compress --images downsample|recompress`` on a damaged input;
* **(b)** the same image pass on any encrypted input (it was never handed the password);
* **(c)** an encrypted document whose page tree is damaged, opened with the CORRECT
  password (``enc_nopages``), plus ``meta set`` on a document with no page tree at all.

Every cell is a child process of the tree's own interpreter (``python -m pdf_tooling``),
stdin ``/dev/null``, a scrubbed environment, absolute 0600 password files and a fresh
working directory per cell. Every cell records ``(rc, stdout, stderr)`` for the real run
and for ``--dry-run``, and every expectation is a ``(dry, real)`` PAIR of the product's
own outcome (rc, ``error.kind``, item ``exit_code``). Nothing here matches an engine's
own wording (GR-011) and nothing pins an operand path substring in stdout (the B-073
sweep has zero headroom); envelopes are compared masked instead.

Fixture and output names never case-fold onto one another (CI's macOS runners have a
case-insensitive filesystem), and ``tmp_path`` there sits under a symlinked ``/var``,
which the mask resolves.

The encrypted-damage cells where a preview cannot see the damage without testing the
password keep their (dry 0, real 1) pair (``B-560`` / ``OR-104``): only the REAL run's
traceback became an envelope, and AC3 freezes those dry stdouts by sha256.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Final, NamedTuple

import pikepdf
import pytest

TESTS_DIR = Path(__file__).resolve().parents[1]
if str(TESTS_DIR) not in sys.path:  # pragma: no cover - import plumbing
    sys.path.insert(0, str(TESTS_DIR))

REPO_ROOT = Path(__file__).resolve().parents[2]
ADO: Final[str] = "--allow-decrypted-output"
MODES: Final[tuple[str, ...]] = ("downsample", "recompress")
TRACEBACK: Final[bytes] = b"Traceback (most recent call last)"

_ENV_DROP = frozenset({"PDF_TOOLING_PASSWORD", "PDF_TOOLING_OWNER_PASSWORD"})


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


def _make_plain(path: Path) -> None:
    pdf = pikepdf.new()
    font = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica
        )
    )
    for index in range(3):
        pdf.add_blank_page(page_size=(612, 792))
        page = pdf.pages[-1]
        page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
        page.Contents = pdf.make_stream(
            f"BT /F1 24 Tf 72 700 Td (Page {index + 1} hello world) Tj ET".encode()
        )
    pdf.save(path, deterministic_id=True)
    pdf.close()


def _make_img(path: Path) -> None:
    """Two pages, one 2400x1800 RGB JPEG XObject each (wider than any page threshold)."""
    from PIL import Image

    pdf = pikepdf.new()
    for index in range(2):
        width, height = 2400, 1800
        image = Image.new("RGB", (width, height))
        pixels = image.load()
        assert pixels is not None
        for x in range(width):
            for band in range(0, height, 60):
                value = (x * 255 // width, (band * 255 // height + index * 40) % 256, 128)
                for y in range(band, min(band + 60, height)):
                    pixels[x, y] = value
        buffer = io.BytesIO()
        image.save(buffer, "JPEG", quality=92)
        pdf.add_blank_page(page_size=(612, 792))
        page = pdf.pages[-1]
        xobject = pikepdf.Stream(pdf, buffer.getvalue())
        xobject.Type = pikepdf.Name.XObject
        xobject.Subtype = pikepdf.Name.Image
        xobject.Width = width
        xobject.Height = height
        xobject.ColorSpace = pikepdf.Name.DeviceRGB
        xobject.BitsPerComponent = 8
        xobject.Filter = pikepdf.Name.DCTDecode
        page.Resources = pikepdf.Dictionary(
            XObject=pikepdf.Dictionary(Im0=pdf.make_indirect(xobject))
        )
        page.Contents = pdf.make_stream(b"q 612 0 0 459 0 100 cm /Im0 Do Q")
    pdf.save(path, deterministic_id=True)
    pdf.close()


def _env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _ENV_DROP}
    env["HOME"] = str(home)
    env["TMPDIR"] = str(home)
    env["NO_COLOR"] = "1"
    env["PYTHONHASHSEED"] = "0"  # pypdf's output order must not move the frozen output hashes
    env["COLUMNS"] = "100"
    return env


class Cell(NamedTuple):
    rc: int
    stdout: str
    stderr: bytes
    work: Path


def _child(argv: list[str], *, cwd: Path, home: Path) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-m", "pdf_tooling", *argv],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        cwd=str(cwd),
        env=_env(home),
    )


class Fixtures(NamedTuple):
    root: Path
    home: Path
    scratch: Path


def build_fixtures(base: Path) -> Fixtures:
    """Every fixture, in sibling directories of *base* (never inside an operand's dir)."""
    root = base / "fx"
    home = base / "home"
    scratch = base / "cells"
    for directory in (root, home, scratch):
        directory.mkdir()
    _make_plain(root / "plain.pdf")
    _make_img(root / "img.pdf")
    shutil.copy(REPO_ROOT / "testdata" / "malformed.pdf", root / "malformed.pdf")
    for name, value in (
        ("good.pw", "u\n"),
        ("bad.pw", "nope\n"),
        ("user.pw", "u\n"),
        ("owner.pw", "o\n"),
    ):
        (root / name).write_text(value)
        (root / name).chmod(0o600)
    plain = (root / "plain.pdf").read_bytes()
    img = (root / "img.pdf").read_bytes()
    (root / "malformed_img.pdf").write_bytes(img[: int(len(img) * 0.6)])
    (root / "trunc.pdf").write_bytes(plain[: int(len(plain) * 0.6)])
    import random

    rng = random.Random(1234)
    (root / "garbage.pdf").write_bytes(
        b"%PDF-1.7\n" + bytes(rng.getrandbits(8) for _ in range(2048))
    )
    last = list(re.finditer(rb"startxref\s+(\d+)", plain))[-1]
    (root / "badxref.pdf").write_bytes(plain[: last.start(1)] + b"99999" + plain[last.end(1) :])
    stripped = plain.rstrip()
    (root / "noeof_tail.pdf").write_bytes(
        stripped[:-6] if stripped.endswith(b"%%EOF") else stripped
    )
    with pikepdf.open(root / "plain.pdf") as pdf:
        del pdf.Root["/Pages"]
        pdf.save(root / "nopages.pdf", deterministic_id=True)
        pdf.save(
            root / "enc_nopages.pdf",
            encryption=pikepdf.Encryption(user="u", owner="o", R=6),
        )
    for source, target, extra in (
        ("plain.pdf", "enc.pdf", ["--user-password-file", "user.pw"]),
        ("img.pdf", "enc_img.pdf", ["--user-password-file", "user.pw"]),
        ("plain.pdf", "enc_owner.pdf", []),
    ):
        done = _child(
            ["encrypt", source, "-O", target, *extra, "--owner-password-file", "owner.pw"],
            cwd=root,
            home=home,
        )
        assert done.returncode == 0, done.stderr.decode(errors="replace")
    enc = (root / "enc.pdf").read_bytes()
    (root / "enc_trunc.pdf").write_bytes(enc[: int(len(enc) * 0.6)])
    return Fixtures(root=root, home=home, scratch=scratch)


@pytest.fixture(scope="module")
def fx(tmp_path_factory: pytest.TempPathFactory) -> Fixtures:
    return build_fixtures(tmp_path_factory.mktemp("pdf176"))


# --------------------------------------------------------------------------- #
# The runner and the product-outcome helpers
# --------------------------------------------------------------------------- #

_CACHE: dict[tuple[str, tuple[str, ...], bool], Cell] = {}
_LOCK = threading.Lock()
_COUNTER = [0]


def _expand(argv: list[str], root: Path) -> list[str]:
    out: list[str] = []
    for arg in argv:
        if arg == "@G":
            out += ["--password-file", str(root / "good.pw")]
        elif arg == "@B":
            out += ["--password-file", str(root / "bad.pw")]
        else:
            out.append(arg)
    return out


def drive(fx: Fixtures, argv: list[str], *, dry: bool, keep_work: bool = False) -> Cell:
    """One child run in a FRESH copy of the fixture directory (a dry run never needs a copy
    to stay clean, but a real one writes into it and no cell may see another's output)."""
    resolved = _expand(argv, fx.root)
    key = (str(fx.root), tuple(resolved), dry)
    with _LOCK:
        if key in _CACHE and not keep_work:
            return _CACHE[key]
        _COUNTER[0] += 1
        work = fx.scratch / f"cell{_COUNTER[0]}"
    shutil.copytree(fx.root, work)
    verb_words = resolved[0].split()
    tail = resolved[1:]
    done = _child(
        [*verb_words, *(["--dry-run"] if dry else []), "-o", "json", *tail], cwd=work, home=fx.home
    )
    cell = Cell(done.returncode, done.stdout.decode(errors="replace"), done.stderr, work)
    if not keep_work:
        # The fixture directory is rebuilt per cell, so nothing reads it afterwards.
        shutil.rmtree(work, ignore_errors=True)
    with _LOCK:
        _CACHE[key] = cell
    return cell


def prefetch(fx: Fixtures, cells: list[tuple[list[str], bool]]) -> None:
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda item: drive(fx, item[0], dry=item[1]), cells))


def tb(cell: Cell) -> int:
    return cell.stderr.count(TRACEBACK)


def mask(stdout: str, work: Path | None = None) -> str:
    """Drop ``duration_ms`` and replace the per-cell scratch root with a constant."""
    text = stdout
    if work is not None:
        # The cell's own directory and the shared fixture root (a password path in `detail`
        # is spelled absolute under it), each as typed and as resolved (macOS `/var`).
        for place, token in ((work, "<WORK>"), (work.parent.parent / "fx", "<FX>")):
            for spelling in sorted({str(place), str(place.resolve())}, key=len, reverse=True):
                text = text.replace(spelling, token)
    try:
        parsed = json.loads(text)
    except ValueError:
        return text

    def strip(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {k: strip(v) for k, v in obj.items() if k != "duration_ms"}
        if isinstance(obj, list):
            return [strip(v) for v in obj]
        return obj

    return json.dumps(strip(parsed), sort_keys=True)


_SIZE_FIELDS = frozenset({"bytes_before", "bytes_after"})
_SIZE_TEXT = re.compile(r"\d+ -> \d+ bytes \([^)]*\)")


def mask_for_hash(cell: Cell) -> str:
    """:func:`mask` minus the byte sizes, which an encrypted fixture's random salts move."""
    text = mask(cell.stdout, cell.work)
    try:
        parsed = json.loads(text)
    except ValueError:
        return text

    def strip(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {k: strip(v) for k, v in obj.items() if k not in _SIZE_FIELDS}
        if isinstance(obj, list):
            return [strip(v) for v in obj]
        if isinstance(obj, str):
            return _SIZE_TEXT.sub("<SIZES>", obj)
        return obj

    return json.dumps(strip(parsed), sort_keys=True)


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def envelope(cell: Cell) -> dict[str, Any]:
    parsed = json.loads(cell.stdout)
    assert isinstance(parsed, dict), cell.stdout[:200]
    return parsed


def outcome(cell: Cell) -> tuple[Any, ...]:
    """``("error", kind, code)`` for an error envelope, ``("items", [exit codes])`` otherwise."""
    parsed = envelope(cell)
    if "error" in parsed:
        error = parsed["error"]
        return ("error", error["kind"], error["code"])
    return ("items", [item["exit_code"] for item in parsed["items"]])


def envelope_code(cell: Cell) -> int:
    """The envelope's own exit code: the error code, the top-level ``exit_code``, or the
    worst item's (``info``-style rows carry ``ok`` and no per-item code)."""
    parsed = envelope(cell)
    if "error" in parsed:
        return int(parsed["error"]["code"])
    if "exit_code" in parsed:
        return int(parsed["exit_code"])
    return max(
        (int(i["exit_code"]) if "exit_code" in i else (0 if i.get("ok") else 1))
        for i in parsed["items"]
    )


def _need(module: Any, name: str) -> Any:
    """A PDF-176 symbol looked up lazily, so its absence is an assertion, not a load error."""
    found = getattr(module, name, None)
    assert found is not None, f"{name} is missing (PDF-176 D4/D5)"
    return found


# --------------------------------------------------------------------------- #
# AC1 -- cell (a), the image pass on a damaged input
# --------------------------------------------------------------------------- #

#: name -> (operand, extra args). ``enc_trunc`` carries the downgrade flag, which every
#: encrypted cell needs to get past the gate to the operand.
AC1_DAMAGED: Final[dict[str, tuple[str, list[str]]]] = {
    "malformed": ("malformed.pdf", []),
    "malformed_img": ("malformed_img.pdf", []),
    "trunc": ("trunc.pdf", []),
    "garbage": ("garbage.pdf", []),
    "nopages": ("nopages.pdf", []),
    "enc_trunc+ado": ("enc_trunc.pdf", [ADO]),
    "noeof_tail": ("noeof_tail.pdf", []),
    "malformed--pages1": ("malformed.pdf", ["--pages", "1"]),
    "noeof_tail--pages1": ("noeof_tail.pdf", ["--pages", "1"]),
}
AC1_CONTROLS: Final[dict[str, tuple[str, list[str]]]] = {
    "plain": ("plain.pdf", []),
    "img": ("img.pdf", []),
    "badxref": ("badxref.pdf", []),
}


def _image_argv(mode: str, operand: str, extra: list[str]) -> list[str]:
    return ["compress", operand, "-O", "out.pdf", "--images", mode, *extra]


def _ac1_cells() -> list[tuple[str, str, bool]]:
    cells: list[tuple[str, str, bool]] = []
    for mode in MODES:
        for name in AC1_DAMAGED:
            cells.append((mode, name, True))
        for name in AC1_CONTROLS:
            cells.append((mode, name, False))
    return cells


AC1_GRID = _ac1_cells()


def _ac1_argv(mode: str, name: str) -> list[str]:
    operand, extra = {**AC1_DAMAGED, **AC1_CONTROLS}[name]
    return _image_argv(mode, operand, extra)


@pytest.mark.parametrize(
    ("mode", "name", "damaged"), AC1_GRID, ids=[f"{m}-{n}" for m, n, _ in AC1_GRID]
)
def test_ac1_image_pass_damaged_input_dry_real_matrix(
    fx: Fixtures, mode: str, name: str, damaged: bool
) -> None:
    argv = _ac1_argv(mode, name)
    dry = drive(fx, argv, dry=True)
    real = drive(fx, argv, dry=False)
    assert tb(dry) == 0 and tb(real) == 0, "a traceback walked out of the product"
    if damaged:
        assert (dry.rc, real.rc) == (1, 1)
        assert outcome(dry)[:2] == ("error", "failure")
        assert outcome(real)[:2] == ("error", "failure")
    else:
        assert (dry.rc, real.rc) == (0, 0)
        assert outcome(real) == ("items", [0])


@pytest.mark.parametrize("mode", MODES)
def test_ac1_image_pass_damaged_input_dry_real_matrix_batch(fx: Fixtures, mode: str) -> None:
    argv = [
        "compress",
        "plain.pdf",
        "malformed.pdf",
        "--out-dir",
        "outd",
        "--images",
        mode,
    ]
    dry = drive(fx, argv, dry=True)
    work_cell = drive(fx, argv, dry=False, keep_work=True)
    try:
        assert tb(dry) == 0 and tb(work_cell) == 0
        assert (dry.rc, work_cell.rc) == (1, 1)
        assert outcome(dry) == ("items", [0, 1])
        assert outcome(work_cell) == ("items", [0, 1])
        written = sorted(p.name for p in (work_cell.work / "outd").iterdir())
        assert len(written) == 1, "plain's output must exist and the damaged row's must not"
    finally:
        shutil.rmtree(work_cell.work, ignore_errors=True)


# --------------------------------------------------------------------------- #
# AC2 -- cell (b), the image pass on an encrypted input
# --------------------------------------------------------------------------- #

PW_FLAGS: Final[dict[str, list[str]]] = {"none": [], "good": ["@G"], "bad": ["@B"]}

#: (fixture, password arm, downgrade flag) -> (dry, real).
AC2_ADO_PAIRS: Final[dict[tuple[str, str], tuple[int, int]]] = {
    ("enc_img", "none"): (6, 6),
    ("enc_img", "good"): (0, 0),
    ("enc_img", "bad"): (0, 6),
    ("enc", "none"): (6, 6),
    ("enc", "good"): (0, 0),
    ("enc", "bad"): (0, 6),
    ("enc_owner", "none"): (0, 0),
    ("enc_owner", "good"): (0, 6),
    ("enc_owner", "bad"): (0, 6),
}
AC2_GRID: Final[list[tuple[str, str, str, bool, tuple[int, int]]]] = [
    (mode, fixture, pw, ado, (5, 5) if not ado else AC2_ADO_PAIRS[(fixture, pw)])
    for mode in MODES
    for fixture in ("enc_img", "enc", "enc_owner")
    for pw in ("none", "good", "bad")
    for ado in (False, True)
]


@pytest.mark.parametrize(
    ("mode", "fixture", "pw", "ado", "expected"),
    AC2_GRID,
    ids=[f"{m}-{f}-{p}-{'ado' if a else 'gate'}" for m, f, p, a, _ in AC2_GRID],
)
def test_ac2_image_pass_encrypted_input_dry_real_matrix(
    fx: Fixtures, mode: str, fixture: str, pw: str, ado: bool, expected: tuple[int, int]
) -> None:
    argv = _image_argv(mode, f"{fixture}.pdf", [*PW_FLAGS[pw], *([ADO] if ado else [])])
    dry = drive(fx, argv, dry=True)
    real = drive(fx, argv, dry=False)
    assert tb(dry) == 0 and tb(real) == 0
    assert (dry.rc, real.rc) == expected
    if ado and expected == (0, 6):
        item = envelope(dry)["items"][0]
        assert item["ok"] is True
        assert item["detail"]["password_verified"] is False
    if not ado:
        assert outcome(real)[:2] == ("error", "refused")


@pytest.mark.parametrize("mode", MODES)
def test_ac2_image_pass_encrypted_input_dry_real_matrix_pages_arm(fx: Fixtures, mode: str) -> None:
    argv = _image_argv(mode, "enc_img.pdf", ["@G", ADO, "--pages", "1"])
    dry = drive(fx, argv, dry=True)
    real = drive(fx, argv, dry=False)
    assert tb(dry) == 0 and tb(real) == 0
    assert (dry.rc, real.rc) == (0, 0)


AC2_STDERR_CELLS: Final[list[tuple[str, str, bool]]] = [
    (mode, fixture, pages)
    for mode in MODES
    for fixture, pages in (("enc_img", False), ("enc", False), ("enc_img", True))
]


@pytest.mark.parametrize(
    ("mode", "fixture", "pages"),
    AC2_STDERR_CELLS,
    ids=[f"{m}-{f}{'-pages1' if p else ''}" for m, f, p in AC2_STDERR_CELLS],
)
def test_ac2_image_pass_encrypted_input_stderr_equals_the_keep_arm(
    fx: Fixtures, mode: str, fixture: str, pages: bool
) -> None:
    """D4.4: on the 6 good-password +ado success cells the real stderr is byte-equal to the
    ``--images keep`` real run's (the product's own warning line only). The ``--pages 1`` cell
    compares against keep WITHOUT ``--pages`` (keep + --pages is rc 2 usage). No pikepdf text
    is matched: equality with the keep arm is the whole check."""
    flags = ["@G", ADO]
    image = drive(
        fx,
        _image_argv(mode, f"{fixture}.pdf", [*flags, *(["--pages", "1"] if pages else [])]),
        dry=False,
    )
    keep = drive(fx, _image_argv("keep", f"{fixture}.pdf", flags), dry=False)
    assert (image.rc, keep.rc) == (0, 0)
    assert image.stderr == keep.stderr


def test_ac2_image_pass_encrypted_input_decisive_arm_writes_a_compressed_output(
    fx: Fixtures,
) -> None:
    """``enc_img`` + good + ado + downsample is (0, 0) with a real output, not merely "no
    traceback": a belt that never passes the password would answer (0, 1) or (0, 6)."""
    image_argv = _image_argv("downsample", "enc_img.pdf", ["@G", ADO])
    keep_argv = ["compress", "enc_img.pdf", "-O", "out.pdf", "--images", "keep", "@G", ADO]
    image = drive(fx, image_argv, dry=False, keep_work=True)
    keep = drive(fx, keep_argv, dry=False, keep_work=True)
    try:
        assert (image.rc, keep.rc) == (0, 0)
        assert envelope(image)["items"][0]["detail"]["images_transformed"] >= 1
        written = image.work / "out.pdf"
        assert written.stat().st_size <= (keep.work / "out.pdf").stat().st_size
        reopened = _child(["info", "out.pdf", "-o", "json"], cwd=image.work, home=fx.home)
        assert reopened.returncode == 0
        assert json.loads(reopened.stdout)["documents"][0]["page_count"] == 2
    finally:
        shutil.rmtree(image.work, ignore_errors=True)
        shutil.rmtree(keep.work, ignore_errors=True)


# --------------------------------------------------------------------------- #
# AC3 -- cell (c), the page tree behind a correct unlock
# --------------------------------------------------------------------------- #

OP = "enc_nopages.pdf"
#: label -> (argv with the operand, gated by the downgrade flag?, expected (dry, real)).
AC3_CELLS: Final[dict[str, tuple[list[str], bool, tuple[int, int]]]] = {
    "text": (["text", OP], False, (1, 1)),
    "tables": (["tables", OP], False, (1, 1)),
    "rasterize": (["rasterize", OP, "--out-dir", "outd"], False, (1, 1)),
    "merge": (["merge", OP, "plain.pdf", "-O", "out.pdf"], True, (1, 1)),
    "extract": (["extract", OP, "--pages", "1", "-O", "out.pdf"], True, (1, 1)),
    "delete": (["delete", OP, "--pages", "1", "-O", "out.pdf"], True, (1, 1)),
    "reorder": (["reorder", OP, "--pages", "1", "-O", "out.pdf"], True, (1, 1)),
    "split": (["split", OP, "--each-page", "--out-dir", "outd"], True, (1, 1)),
    "rotate": (["rotate", OP, "--pages", "1", "--angle", "90", "-O", "out.pdf"], True, (1, 1)),
    "watermark": (["watermark", OP, "--text", "W", "-O", "out.pdf"], True, (0, 1)),
    "stamp": (["stamp", OP, "--from", "plain.pdf", "-O", "out.pdf"], True, (0, 1)),
    "stamp-as-source": (["stamp", "plain.pdf", "--from", OP, "-O", "out.pdf"], True, (0, 1)),
    "meta-set": (["meta set", OP, "--title", "T", "-O", "out.pdf"], True, (0, 1)),
    "compress-downsample": (
        ["compress", OP, "-O", "out.pdf", "--images", "downsample"],
        True,
        (0, 1),
    ),
    "compress-recompress": (
        ["compress", OP, "-O", "out.pdf", "--images", "recompress"],
        True,
        (0, 1),
    ),
}
#: Masked dry stdout sha256 of the six (0, 1) cells, measured at base (``OR-104`` freeze).
#: The first three measured again for PDF-196, which adds one line to ``warnings``.
AC3_DRY_FREEZE: Final[dict[str, str]] = {
    "watermark": "2a0ef6d439e6e3fe0a60fbd78f304f00d3f333cc9c6f66debd5acf9f85ad6f26",
    "stamp": "1590f48b0dd2c875801dc839f96e6242604dfc977ea542f0306aa4ae94d9099a",
    "stamp-as-source": "efcffcdc0aeb75ef515f81ede8af06b218dae5bec6b7b3c74b74270644501764",
    "meta-set": "7192c439fdacfdb103169a72b33e4f2fa2348fe213b67e8d5fa1c6f46bb4f627",
    "compress-downsample": "d5e263df4df10caf940966d9092415058f28928a5d662a3e79b4c1d28e4c3e30",
    "compress-recompress": "d5e263df4df10caf940966d9092415058f28928a5d662a3e79b4c1d28e4c3e30",
}


def _ac3_argv(label: str) -> list[str]:
    argv, gated, _ = AC3_CELLS[label]
    return [*argv, "@G", *([ADO] if gated else [])]


@pytest.mark.parametrize("label", sorted(AC3_CELLS))
def test_ac3_page_tree_after_unlock_dry_real_matrix(fx: Fixtures, label: str) -> None:
    expected = AC3_CELLS[label][2]
    argv = _ac3_argv(label)
    dry = drive(fx, argv, dry=True)
    real = drive(fx, argv, dry=False)
    assert tb(dry) == 0 and tb(real) == 0, "a traceback walked out of the product"
    assert (dry.rc, real.rc) == expected, (
        "no cell may exit rc 2 (usage): it never reached the operand"
    )
    assert outcome(real)[:2] == ("error", "failure")
    # `stamp --from` prefixes its own "--from is malformed (...)" context.
    assert "could not read PDF:" in envelope(real)["error"]["message"]
    if expected == (0, 1):
        # The OR-104 freeze: a preview never tests a supplied password (X-89), so the dry
        # row stays `planned: <verb>`, and its masked stdout is byte-identical to base.
        assert envelope(dry)["items"][0]["message"].startswith("planned: ")
        assert sha(mask_for_hash(dry)) == AC3_DRY_FREEZE[label]
    else:
        assert outcome(dry)[:2] == ("error", "failure")


# --------------------------------------------------------------------------- #
# AC4 -- the sibling census: no traceback cell on any PDF-operand verb
# --------------------------------------------------------------------------- #

#: Leaves with no PDF operand (never a census row). A new verb in neither this set nor
#: ``AC4_ROWS`` fails the registry-coverage assert.
NO_PDF_OPERAND: Final[frozenset[str]] = frozenset(
    {"version", "doctor", "create", "convert", "compose"}
)
#: The one cell that is rc 2 by design: ``encrypt`` refuses ``--password-file``.
USAGE_BY_DESIGN: Final[frozenset[tuple[str, str]]] = frozenset({("encrypt", "enc_nopages")})
#: row label -> argv with ``{op}``; ``{out}`` is a fresh output path, ``{dir}`` a fresh dir.
AC4_ROWS: Final[dict[str, list[str]]] = {
    "info": ["info", "{op}"],
    "text": ["text", "{op}"],
    "tables": ["tables", "{op}"],
    "rasterize": ["rasterize", "{op}", "--out-dir", "outd"],
    "repair": ["repair", "{op}", "-O", "out.pdf"],
    "linearize": ["linearize", "{op}", "-O", "out.pdf"],
    "decrypt": ["decrypt", "{op}", "-O", "out.pdf"],
    "permissions": ["permissions", "{op}"],
    "meta get": ["meta get", "{op}"],
    "ocr": ["ocr", "{op}", "-O", "out.pdf"],
    "merge": ["merge", "{op}", "plain.pdf", "-O", "out.pdf"],
    "split": ["split", "{op}", "--each-page", "--out-dir", "outd"],
    "extract": ["extract", "{op}", "--pages", "1", "-O", "out.pdf"],
    "delete": ["delete", "{op}", "--pages", "1", "-O", "out.pdf"],
    "rotate": ["rotate", "{op}", "--pages", "1", "--angle", "90", "-O", "out.pdf"],
    "reorder": ["reorder", "{op}", "--pages", "1", "-O", "out.pdf"],
    "watermark": ["watermark", "{op}", "--text", "W", "-O", "out.pdf"],
    "stamp": ["stamp", "{op}", "--from", "plain.pdf", "-O", "out.pdf"],
    "meta set": ["meta set", "{op}", "--title", "T", "-O", "out.pdf"],
    "encrypt": ["encrypt", "{op}", "-O", "out.pdf", "--owner-password-file", "owner.pw"],
    "compress": ["compress", "{op}", "-O", "out.pdf"],
    "compress --images downsample": [
        "compress",
        "{op}",
        "-O",
        "out.pdf",
        "--images",
        "downsample",
    ],
}
#: The 13 verbs that carry the downgrade flag; without it each stops at rc 5 before the operand.
AC4_GATED: Final[frozenset[str]] = frozenset(
    {
        "compress",
        "compress --images downsample",
        "delete",
        "extract",
        "linearize",
        "merge",
        "meta set",
        "ocr",
        "reorder",
        "repair",
        "rotate",
        "split",
        "stamp",
        "watermark",
    }
)
AC4_FIXTURES: Final[tuple[str, ...]] = ("nopages", "malformed", "enc_nopages")
AC4_VERB_FLOOR: Final[int] = 21


def registry_leaves() -> list[str]:
    """Every leaf command of the CLI registry, ``meta get`` and ``meta set`` separate."""
    import typer.main

    from pdf_tooling.cli.main import app

    leaves: list[str] = []

    def walk(command: Any, path: tuple[str, ...]) -> None:
        children = getattr(command, "commands", None)
        if children is not None:
            for name in sorted(children):
                walk(children[name], (*path, name))
            return
        leaves.append(" ".join(path))

    walk(typer.main.get_command(app), ())
    return leaves


def _row_argv(label: str, fixture: str) -> list[str]:
    op = f"{fixture}.pdf"
    argv = [op if arg == "{op}" else arg for arg in AC4_ROWS[label]]
    if fixture == "enc_nopages":
        argv += ["@G"]  # for `encrypt` this is the USAGE_BY_DESIGN cell: it rejects --password-file
        if label in AC4_GATED:
            argv += [ADO]
    return argv


def _ac4_census() -> list[tuple[str, str, bool]]:
    return [
        (label, fixture, dry)
        for label in AC4_ROWS
        for fixture in AC4_FIXTURES
        for dry in (True, False)
    ]


def test_ac4_sibling_census_has_no_traceback_cell(fx: Fixtures) -> None:
    leaves = registry_leaves()
    operand_verbs = [leaf for leaf in leaves if leaf not in NO_PDF_OPERAND]
    assert len(operand_verbs) >= AC4_VERB_FLOOR, f"only {len(operand_verbs)} PDF-operand verbs"
    row_verbs = {label.split(" --images")[0] for label in AC4_ROWS}
    missing = [verb for verb in operand_verbs if verb not in row_verbs]
    assert not missing, f"registry verbs with no flag-table row: {missing}"
    assert not (row_verbs - set(operand_verbs)), "a flag-table row names no registry verb"

    # Reach: every row must get past usage validation on a good document, or it cannot
    # vouch for the cells below it. `ocr` is host-dependent (rc 3 with no engine), and
    # `decrypt` on an unencrypted file is rc 4; neither is a usage error.
    for label in AC4_ROWS:
        plain_argv = [("plain.pdf" if a == "{op}" else a) for a in AC4_ROWS[label]]
        for dry in (True, False):
            reach = drive(fx, plain_argv, dry=dry)
            assert reach.rc != 2, (
                f"{label} ({'dry' if dry else 'real'}) is a usage error on plain.pdf"
            )

    cells = _ac4_census()
    prefetch(fx, [(_row_argv(label, fixture), dry) for label, fixture, dry in cells])
    offenders: list[str] = []
    for label, fixture, dry in cells:
        cell = drive(fx, _row_argv(label, fixture), dry=dry)
        name = f"{label} / {fixture} / {'dry' if dry else 'real'}"
        if tb(cell):
            offenders.append(f"{name}: traceback")
            continue
        verb = label.split(" --images")[0]
        if (verb, fixture) in USAGE_BY_DESIGN:
            if cell.rc != 2:
                offenders.append(f"{name}: expected rc 2 (usage by design), got {cell.rc}")
            continue
        if cell.rc == 2:
            offenders.append(f"{name}: rc 2")
            continue
        try:
            code = envelope_code(cell)
        except (ValueError, KeyError, TypeError):
            offenders.append(f"{name}: stdout is not an envelope: {cell.stdout[:80]!r}")
            continue
        from pdf_tooling.cli.exit_codes import ALL_EXIT_CODES

        if code not in ALL_EXIT_CODES:
            offenders.append(f"{name}: exit_code {code} not in the contract")
    assert not offenders, "\n".join(offenders)


# --------------------------------------------------------------------------- #
# AC5 -- a predicted failure IS the real envelope
# --------------------------------------------------------------------------- #

AC5_CELLS: Final[tuple[str, ...]] = (
    "malformed",
    "malformed_img",
    "trunc",
    "enc_trunc+ado",
    "noeof_tail",
    "malformed--pages1",
    "noeof_tail--pages1",
)
AC5_GRID = [(mode, name) for mode in MODES for name in AC5_CELLS]


@pytest.mark.parametrize(("mode", "name"), AC5_GRID, ids=[f"{m}-{n}" for m, n in AC5_GRID])
def test_ac5_predicted_failure_is_the_real_envelope(fx: Fixtures, mode: str, name: str) -> None:
    """(i) the preview's whole envelope is the real run's, masked."""
    argv = _ac1_argv(mode, name)
    dry = drive(fx, argv, dry=True)
    real = drive(fx, argv, dry=False)
    assert mask(dry.stdout, dry.work) == mask(real.stdout, real.work)


#: The 4 cells where ``_select_pages_set``'s ``open_document`` raises (with the operand as
#: ``path``); on the other 10 the adapter raises and carries no path (D4.2 is dropped).
AC5_PAGES_ARMS: Final[frozenset[str]] = frozenset({"malformed--pages1", "noeof_tail--pages1"})


@pytest.mark.parametrize(("mode", "name"), AC5_GRID, ids=[f"{m}-{n}" for m, n in AC5_GRID])
def test_ac5_predicted_failure_is_the_real_envelope_path_value(
    fx: Fixtures, mode: str, name: str
) -> None:
    """(iii-value) real ``error.path`` is null on the 10 adapter-raised cells and the operand
    string on the 4 ``--pages 1`` cells. Compared as a field of the parsed envelope."""
    real = drive(fx, _ac1_argv(mode, name), dry=False)
    expected = AC1_DAMAGED[name][0] if name in AC5_PAGES_ARMS else None
    assert envelope(real)["error"]["path"] == expected


@pytest.mark.parametrize(("mode", "name"), AC5_GRID, ids=[f"{m}-{n}" for m, n in AC5_GRID])
def test_ac5_predicted_failure_is_the_real_envelope_path_parity(
    fx: Fixtures, mode: str, name: str
) -> None:
    """(iii-parity) the preview's ``error.path`` equals the real run's."""
    argv = _ac1_argv(mode, name)
    dry = envelope(drive(fx, argv, dry=True))
    real = envelope(drive(fx, argv, dry=False))
    assert dry["error"]["path"] == real["error"]["path"]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("pw", ["none", "bad"])
def test_ac5_predicted_failure_is_the_real_envelope_auth_arm(
    fx: Fixtures, mode: str, pw: str
) -> None:
    """(ii) on ``enc_img`` + ado the image arm's real ``error`` object equals the keep arm's,
    ``path`` included (both null: the structural pass attaches none)."""
    flags = [*PW_FLAGS[pw], ADO]
    image = drive(fx, _image_argv(mode, "enc_img.pdf", flags), dry=False)
    keep = drive(fx, _image_argv("keep", "enc_img.pdf", flags), dry=False)
    assert (image.rc, keep.rc) == (6, 6)
    assert envelope(image)["error"] == envelope(keep)["error"]


# --------------------------------------------------------------------------- #
# AC6 -- frozen where it already worked
# --------------------------------------------------------------------------- #

AC6_KEEP_CELLS: Final[dict[str, tuple[str, list[str]]]] = {
    "plain": ("plain.pdf", []),
    "malformed": ("malformed.pdf", []),
    "noeof_tail": ("noeof_tail.pdf", []),
    "nopages": ("nopages.pdf", []),
    "enc-none": ("enc.pdf", [ADO]),
    "enc-good": ("enc.pdf", ["@G", ADO]),
    "enc-bad": ("enc.pdf", ["@B", ADO]),
    "enc_owner": ("enc_owner.pdf", [ADO]),
    "enc_nopages-good": ("enc_nopages.pdf", ["@G", ADO]),
}
#: ``f"{cell}/{dry|real}"`` -> sha256 of :func:`mask_for_hash`, measured at base.
AC6_KEEP_FREEZE: Final[dict[str, str]] = {
    "plain/dry": "461cadb0e270003aa066340185ac3a491f01aa3f92570721f4c88f1331e67f18",
    "plain/real": "42691f5a295742faa3c9ab7b320d3b0cda7a408b43797a76c7547ea4ba06db66",
    "malformed/dry": "e3248a57b1fda8c1f1a9d94b744051cf5c9c0befc48e996df96eba2f4f7a37d0",
    "malformed/real": "e3248a57b1fda8c1f1a9d94b744051cf5c9c0befc48e996df96eba2f4f7a37d0",
    "noeof_tail/dry": "ec5e2a3b94de4108b2973ed57d7ff43cee0df08d2eafd53943d1f2b5b8d262d1",
    "noeof_tail/real": "b3de64858e022e7ce6d7c7980b2f995d01905d0738b8954edaa32a40ccdeb7bf",
    "nopages/dry": "7a570b9261adb61af08b369fdec00c14b0d2276546a40af708d9719f64ac297c",
    "nopages/real": "0081df667dc9b2ccef551d909d9018fa84b26cf17e5039ca8a3b0b7046faf4fa",
    "enc-none/dry": "18c1257a09f18f82172f30da1a2f59752be0a70cede631a34cc750d83df5235f",
    "enc-none/real": "eb75c8732dfe54867b0b2acb08c44fe70eaf359eed8e243aa3fad0ed6002600c",
    "enc-good/dry": "8435c10c2115ff10bf19d8561bd7331ec525a8f968b69e2a0dc45d92035136c0",
    "enc-good/real": "bbb589f668129cffbf01bfb755e43087dbe0850665ff931c8f453b45f0a8dad9",
    "enc-bad/dry": "a12194651385d17a2cdfd71b1df95bc692b12f8f162bfac5c9c23d09c5a41ea9",
    "enc-bad/real": "a19a546c8f38c1dbf0e84680bb6c6406a668fbaf54b73214456d33e8a4ca6ab9",
    "enc_owner/dry": "85a9da9c6aba96ffb2630e6feedd56110c02654cbaaf8daadc0b57e603eaa28c",
    "enc_owner/real": "448294acbd6d7b1dc2e513ac25c8d9b556740bba323c5f397b36dc1a4372b0ee",
    "enc_nopages-good/dry": "d5e263df4df10caf940966d9092415058f28928a5d662a3e79b4c1d28e4c3e30",
    "enc_nopages-good/real": "0081df667dc9b2ccef551d909d9018fa84b26cf17e5039ca8a3b0b7046faf4fa",
}
#: ``f"{mode}/{cell}"`` -> (sha256 of the masked dry stdout, :func:`masked_output_sha` of the
#: real output, :func:`structure_digest` of it). The output file's raw sha256 is not a base
#: literal (the structural pass's qpdf save writes a time-varying trailer ``/ID``); the freeze is
#: the sha256 with that one array zeroed. The digest is a readable diagnostic, NOT the freeze.
AC6_IMAGE_FREEZE: Final[dict[str, tuple[str, str, str]]] = {
    "downsample/plain": (
        "461cadb0e270003aa066340185ac3a491f01aa3f92570721f4c88f1331e67f18",
        "1eb566a244304b70b95f17de9089dd530f29cde7092ac35cdcaf2c0b491e9a4b",
        "3:[[], [], []]",
    ),
    "downsample/img": (
        "9ac0c55b7657d8df48d9e5ca7924d3d67732f6c75b1fa049a9079fd80a1bfb7e",
        "71ec5f99a0533e55adcbb41b3e1b48c1515274a238cad0b66456773f4eb7d19e",
        "2:[[(1275, 956, '/DCTDecode')], [(1275, 956, '/DCTDecode')]]",
    ),
    "downsample/badxref": (
        "62603aa2fddbc1ad5fb806dafae6672caf0782373b959d44ca50366c7c8afbe8",
        "1eb566a244304b70b95f17de9089dd530f29cde7092ac35cdcaf2c0b491e9a4b",
        "3:[[], [], []]",
    ),
    "recompress/plain": (
        "461cadb0e270003aa066340185ac3a491f01aa3f92570721f4c88f1331e67f18",
        "1eb566a244304b70b95f17de9089dd530f29cde7092ac35cdcaf2c0b491e9a4b",
        "3:[[], [], []]",
    ),
    "recompress/img": (
        "9ac0c55b7657d8df48d9e5ca7924d3d67732f6c75b1fa049a9079fd80a1bfb7e",
        "90384113fc97f5a5d2ef76448e6238783357ebde01eeb4d38866fcd2534d0166",
        "2:[[(2400, 1800, '/DCTDecode')], [(2400, 1800, '/DCTDecode')]]",
    ),
    "recompress/badxref": (
        "62603aa2fddbc1ad5fb806dafae6672caf0782373b959d44ca50366c7c8afbe8",
        "1eb566a244304b70b95f17de9089dd530f29cde7092ac35cdcaf2c0b491e9a4b",
        "3:[[], [], []]",
    ),
}


def masked_output_sha(path: Path) -> str:
    """sha256 of the file with the trailer ``/ID`` hex digits zeroed (AC6).

    The structural pass's ``pdf.save`` writes a time-varying trailer ``/ID`` and nothing else
    in the output moves, so the raw file sha256 cannot be a base literal. The array is located
    by CONTENT (never by offset): exactly one ``/ID [<..><..>]`` in the file, whose hex equals
    pikepdf's ``trailer["/ID"]``. A classic ``trailer << >>`` and an ``/Type /XRef`` stream
    dictionary both qualify.
    """
    raw = path.read_bytes()
    with pikepdf.open(path) as pdf:
        ids = tuple(bytes(item).hex() for item in pdf.trailer["/ID"])
    arrays = list(re.finditer(rb"/ID\s*\[", raw))
    assert len(arrays) == 1, f"expected exactly one /ID array, found {len(arrays)}"
    found = re.compile(rb"/ID\s*\[\s*<([0-9A-Fa-f]*)>\s*<([0-9A-Fa-f]*)>\s*\]").match(
        raw, arrays[0].start()
    )
    assert found is not None, "the /ID array is not two hex strings"
    assert tuple(found.group(i).decode().lower() for i in (1, 2)) == ids
    masked = bytearray(raw)
    for group in (1, 2):
        start, end = found.span(group)
        masked[start:end] = b"0" * (end - start)
    return hashlib.sha256(bytes(masked)).hexdigest()


def structure_digest(path: Path) -> str:
    """Page count plus every image's (width, height, filter) per page, as a string."""
    with pikepdf.open(path) as pdf:
        pages = []
        for page in pdf.pages:
            images = [
                (int(x.Width), int(x.Height), str(x.get("/Filter")))
                for x in page.get_images().values()
            ]
            pages.append(images)
    return f"{len(pages)}:{pages}"


def _keep_argv(cell: str) -> list[str]:
    operand, extra = AC6_KEEP_CELLS[cell]
    return _image_argv("keep", operand, extra)


@pytest.mark.parametrize("cell", sorted(AC6_KEEP_CELLS))
def test_ac6_keep_arm_and_succeeding_cells_are_frozen(fx: Fixtures, cell: str) -> None:
    argv = _keep_argv(cell)
    for tier, dry in (("dry", True), ("real", False)):
        got = drive(fx, argv, dry=dry)
        assert tb(got) == 0
        assert sha(mask_for_hash(got)) == AC6_KEEP_FREEZE[f"{cell}/{tier}"], (
            f"the --images keep arm moved on {cell} ({tier})"
        )


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("cell", sorted(AC1_CONTROLS))
def test_ac6_keep_arm_and_succeeding_cells_are_frozen_image_arms(
    fx: Fixtures, mode: str, cell: str
) -> None:
    argv = _ac1_argv(mode, cell)
    dry = drive(fx, argv, dry=True)
    real = drive(fx, argv, dry=False, keep_work=True)
    try:
        assert (dry.rc, real.rc) == (0, 0)
        dry_sha, out_sha, digest_literal = AC6_IMAGE_FREEZE[f"{mode}/{cell}"]
        assert sha(mask_for_hash(dry)) == dry_sha
        out_file = real.work / "out.pdf"
        produced = masked_output_sha(out_file)
        digest = structure_digest(out_file)
        assert produced == out_sha, f"masked output sha moved; geometry digest is {digest}"
        assert digest == digest_literal  # diagnostic only: geometry and filter, not quality
    finally:
        shutil.rmtree(real.work, ignore_errors=True)


# --------------------------------------------------------------------------- #
# AC7 -- no new code, key or flag
# --------------------------------------------------------------------------- #

#: The union of key paths over the BASE envelopes of the AC1-AC3 cells: ``--images keep``,
#: the error envelopes, and the base's succeeding image-pass envelope (the only place the
#: ``images_*`` detail keys exist). Measured at base.
BASE_KEY_PATHS: Final[frozenset[str]] = frozenset(
    {
        "dry_run",
        "duration_ms",
        "error",
        "error.code",
        "error.kind",
        "error.message",
        "error.path",
        "exit_code",
        "items",
        "items[].bytes_after",
        "items[].bytes_before",
        "items[].detail",
        "items[].detail.images_skipped",
        "items[].detail.images_transformed",
        "items[].detail.password_source",
        "items[].detail.password_verified",
        "items[].detail.planned_refusal",
        "items[].detail.would_exit",
        "items[].duration_ms",
        "items[].exit_code",
        "items[].input",
        "items[].message",
        "items[].ok",
        "items[].output",
        "schema_version",
        "verb",
        "warnings",
    }
)
#: sha256 of ``compress --help`` and ``--help`` at base (``NO_COLOR``, ``COLUMNS=100``), after
#: :func:`normalise_help`. The raw bytes are NOT host-independent: ``--threads`` prints
#: ``(default min(8, os.cpu_count()))``, so a 4-vCPU CI runner prints ``(default 4)`` where an
#: 8+-core dev host prints ``(default 8)`` (reproduced: PYTHON_CPU_COUNT=4 gives the CI hash).
#: Measured at base ``d38230c`` and on the branch, at cpu counts 4 and 32: all equal.
HELP_FREEZE: Final[dict[str, str]] = {
    "compress": "feb0fb39acb1475f09f696a0647a4bbcbe622ae1a6ed510011690bbfc604f811",
    "root": "79844900e94107c9f533105ec6200961b6bcce62b719aef3593c644d296cacfc",
}


def normalise_help(stdout: bytes) -> bytes:
    """Replace the host's CPU-count default in the ``--threads`` line with ``<N>``.

    That one number is the only host-dependent byte in either help text; every other byte,
    including the line wrapping, is compared as is. The caller asserts the placeholder is present
    so the substitution cannot silently stop matching.
    """
    return re.sub(
        rb"(Worker cap for multi-file operations\s+\(default )\d+(\))", rb"\1<N>\2", stdout
    )


def key_paths(value: Any, prefix: str = "") -> set[str]:
    paths: set[str] = set()
    if isinstance(value, dict):
        for key, child in value.items():
            here = f"{prefix}.{key}" if prefix else key
            paths.add(here)
            paths |= key_paths(child, here)
    elif isinstance(value, list):
        for child in value:
            paths |= key_paths(child, f"{prefix}[]")
    return paths


def test_ac7_exit_codes_and_keys_come_from_the_existing_contract(fx: Fixtures) -> None:
    from pdf_tooling.cli.exit_codes import ALL_EXIT_CODES

    cells: list[Cell] = []
    for mode in MODES:
        for name in {**AC1_DAMAGED, **AC1_CONTROLS}:
            for dry in (True, False):
                cells.append(drive(fx, _ac1_argv(mode, name), dry=dry))
    for mode, fixture, pw, ado, _ in AC2_GRID:
        argv = _image_argv(mode, f"{fixture}.pdf", [*PW_FLAGS[pw], *([ADO] if ado else [])])
        cells += [drive(fx, argv, dry=True), drive(fx, argv, dry=False)]
    for label in AC3_CELLS:
        cells += [drive(fx, _ac3_argv(label), dry=True), drive(fx, _ac3_argv(label), dry=False)]
    paths: set[str] = set()
    for cell in cells:
        assert cell.rc in ALL_EXIT_CODES
        parsed = envelope(cell)
        assert parsed["schema_version"] == 1
        paths |= key_paths(parsed)
    extra = paths - BASE_KEY_PATHS
    assert not extra, f"new JSON key path(s): {sorted(extra)}"
    for name, argv in (("compress", ["compress", "--help"]), ("root", ["--help"])):
        done = _child(argv, cwd=fx.root, home=fx.home)
        assert done.returncode == 0
        normalised = normalise_help(done.stdout)
        assert b"(default <N>)" in normalised, "the --threads line moved; the normaliser is blind"
        assert hashlib.sha256(normalised).hexdigest() == HELP_FREEZE[name]


# --------------------------------------------------------------------------- #
# AC8 -- the dry image probe is pure and secret-free
# --------------------------------------------------------------------------- #


def _listing(directory: Path) -> dict[str, str]:
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(directory.iterdir())
        if p.is_file()
    }


def _policy() -> Any:
    from pdf_tooling.safety.policy import SafetyPolicy

    return SafetyPolicy(
        dry_run=True,
        force=False,
        in_place=False,
        backup=True,
        assume_yes=False,
        is_tty=False,
        threads=1,
    )


AC8_CELLS: Final[list[tuple[str, list[str], str, int]]] = [
    # (label, operands, password arm, expected probe calls)
    ("malformed", ["malformed.pdf"], "none", 1),
    ("plain", ["img.pdf"], "none", 1),
    ("batch", ["plain.pdf", "malformed.pdf"], "none", 2),
    ("enc-none", ["enc_img.pdf"], "none", 0),  # rc 6 comes from the seam before any probe
    ("enc-good", ["enc_img.pdf"], "good", 0),  # X-89: encrypted + resolvable password: no probe
    # The only case where the image probe runs while a secret IS resolvable: an unencrypted
    # operand with a password source. The probe must still read it 0 times.
    ("plain-pw", ["img.pdf"], "good", 1),
    ("malformed-pw", ["malformed.pdf"], "good", 1),
]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("label", "operands", "pw", "calls_expected"), AC8_CELLS, ids=[c[0] for c in AC8_CELLS]
)
def test_ac8_image_pass_dry_probe_is_secret_free_and_writes_nothing(
    fx: Fixtures,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    label: str,
    operands: list[str],
    pw: str,
    calls_expected: int,
) -> None:
    from pdf_tooling.errors import PdfToolingError
    from pdf_tooling.ops import optimize as optimize_ops
    from pdf_tooling.ops.document_password import PasswordSource
    from pdf_tooling.safety import atomic

    factory = _need(optimize_ops, "_image_pass_dry_probe")
    work = tmp_path / "cell"
    shutil.copytree(fx.root, work)
    before = _listing(work)
    scratch_tmp = tmp_path / "tmpdir"
    scratch_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch_tmp))
    monkeypatch.setattr(tempfile, "tempdir", None)
    reads: list[int] = []
    calls: list[str] = []

    def thunk() -> Any:
        reads.append(1)
        raise AssertionError("the secret must never be read by a preview")

    password = (
        PasswordSource(slot="password", source="file:/x/pw", read=thunk)
        if pw != "none"
        else PasswordSource(slot="password", source=None, read=thunk)
    )

    def _no_writer(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a preview must not create or write through a writer")

    for attribute in ("__enter__", "_plan", "_open_temp"):
        monkeypatch.setattr(atomic.AtomicWriter, attribute, _no_writer)

    def counting_factory(*args: Any, **kwargs: Any) -> Any:
        probe = factory(*args, **kwargs)

        def wrapper(data: bytes, path: Path) -> object:
            calls.append(path.name)
            return probe(data, path)

        return wrapper

    monkeypatch.setattr(optimize_ops, "_image_pass_dry_probe", counting_factory)
    sources = [work / name for name in operands]
    out_dir = work / "outd" if len(sources) > 1 else None
    try:
        optimize_ops.compress_run(
            sources,
            lossless=False,
            images=mode,
            image_dpi=150.0,
            image_quality=75,
            pages_spec=None,
            output=None if out_dir is not None else work / "out.pdf",
            out_dir=out_dir,
            name_template=None,
            in_place=False,
            policy=_policy(),
            password=password,
        )
    except PdfToolingError:
        assert label in {"malformed", "malformed-pw", "enc-none"}
    assert not reads, "the dry image probe read the secret"
    assert len(calls) == calls_expected, calls
    assert _listing(work) == before
    assert tempfile.gettempdir() == str(scratch_tmp)
    assert sorted(os.listdir(scratch_tmp)) == []
