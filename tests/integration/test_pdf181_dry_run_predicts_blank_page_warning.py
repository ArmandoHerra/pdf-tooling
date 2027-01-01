"""PDF-181 (OR-87) -- ``watermark`` / ``stamp`` ``--dry-run`` predict the blank-page warning.

The defect: ``pdftooling --dry-run watermark nc.pdf --text W -O d.pdf -o json``, where
page 1 of ``nc.pdf`` has no ``/Contents``, exited ``0`` with ``warnings: []`` and an
empty stderr, while the real run of the same argv publishes (and prints as a
``warning:`` line) ``blank page(s) with no content stream: [1] -- ...``. ``stamp`` did
the same. The dry run now reads the pages without a content stream from the ONE open
``DryOpenProbe`` already performs, intersects them with the page selection PDF-162
already resolves, and prepends ``_blank_warning(...)`` -- the real run's own producer.

Every expected string is built by calling the product's own producer
(``ops.overlay._blank_warning``) and the product's own ``warning: `` stderr form.
Assertions on operand-bearing values are equalities on whole lists and strings, never
``assert <operand> in <output>`` (``SWEEP_1_CEILING`` stays 79). Fixtures are built once
per module; ``nullc`` / ``dang0`` are RAW BYTES because pikepdf refuses to build either
(and ``del page.Contents`` would give an ``nc``-shaped page on which the decisive arms go
blind), and the builder asserts the shape it produced before any arm runs.

AC5 records a boundary, it does not close it (hand-up 1): an encrypted input that needs a
supplied password is never opened by a preview (X-89), so its preview cannot predict the
line.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import pytest

TESTS_DIR = Path(__file__).resolve().parents[1]
if str(TESTS_DIR) not in sys.path:  # pragma: no cover - import plumbing
    sys.path.insert(0, str(TESTS_DIR))

from fs_snapshot import assert_unchanged, snapshot  # noqa: E402
from integration.test_cross_filesystem import (  # noqa: E402
    LADDER_MESSAGE,
    find_second_filesystem,
)
from integration.test_pdf156_writer_warnings_in_envelope import (  # noqa: E402
    ENVELOPE_KEYS,
    deg,
)
from pdf_tooling.ops.overlay import (  # noqa: E402
    VERB_STAMP,
    VERB_WATERMARK,
    _blank_warning,
    _drawable_text,
)
from registry import run_cli  # noqa: E402

VERBS: Final[tuple[str, ...]] = (VERB_WATERMARK, VERB_STAMP)
STDERR_PREFIX: Final[str] = "warning: "
ADO: Final[str] = "--allow-decrypted-output"
SRC: Final[Path] = Path(__file__).resolve().parents[2] / "src" / "pdf_tooling"


def BLANK(pages: tuple[int, ...]) -> str:  # noqa: N802 - the spec's own spelling
    entries = _blank_warning(pages)
    assert len(entries) == 1, pages
    return entries[0]


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


def _pikepdf_variant(source: Path, target: Path, mutate: Any, **save: Any) -> None:
    import pikepdf

    with pikepdf.open(source) as pdf:
        mutate(pdf)
        pdf.save(target, **save)


def _raw_contents_variant(source: Path, target: Path, contents: bytes) -> None:
    """Splice ``/Contents <contents>`` into the single page dict, rebuilding the xref."""
    import pikepdf

    plain = target.with_name(target.name + ".plain")
    with pikepdf.open(source) as pdf:
        pdf.save(
            plain,
            object_stream_mode=pikepdf.ObjectStreamMode.disable,
            compress_streams=False,
            qdf=False,
        )
    data = plain.read_bytes()
    plain.unlink()
    cut = re.search(rb"(?m)^xref\r?\n", data)
    assert cut is not None, "no classic xref table in the plain save"
    body, old_trailer = data[: cut.start()], data[cut.start() :]
    root = re.search(rb"/Root (\d+ 0 R)", old_trailer)
    info = re.search(rb"/Info (\d+ 0 R)", old_trailer)
    assert root is not None
    pattern = re.compile(rb"/Type\s*/Page\s*>>")
    assert len(pattern.findall(body)) == 1, "the page dictionary needle must occur exactly once"
    body = pattern.sub(lambda _m: b"/Contents " + contents + b" /Type /Page >>", body, count=1)
    ids = sorted(int(m.group(1)) for m in re.finditer(rb"(?m)^(\d+) 0 obj", body))
    assert ids == list(range(1, len(ids) + 1)), ids
    size = len(ids) + 1
    assert size <= 999, "object 999 must not exist (dang0's reference must dangle)"
    offsets = {int(m.group(1)): m.start() for m in re.finditer(rb"(?m)^(\d+) 0 obj", body)}
    xref_at = len(body)
    table = b"xref\n0 %d\n0000000000 65535 f \n" % size
    table += b"".join(b"%010d 00000 n \n" % offsets[number] for number in ids)
    trailer = b"trailer\n<< /Root " + root.group(1)
    if info is not None:
        trailer += b" /Info " + info.group(1)
    trailer += b" /Size %d >>\nstartxref\n%d\n%%%%EOF\n" % (size, xref_at)
    target.write_bytes(body + table + trailer)


def _indirect_null_contents(target: Path) -> None:
    """Two pages: page 1 has a content stream; page 2's ``/Contents`` is ``4 0 R`` and
    object 4 is itself ``5 0 R``, which is ``null`` (a reference chain pypdf cannot
    resolve: reading it raises ``AttributeError`` inside pypdf's object cache)."""
    objs = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Kids [3 0 R 6 0 R] /Count 2 >>",
        3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 7 0 R >>",
        4: b"5 0 R",
        5: b"null",
        6: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R >>",
        7: b"<< /Length 18 >>\nstream\nBT /F1 1 Tf ET\n  \nendstream",
    }
    body = b"%PDF-1.7\n"
    offsets: dict[int, int] = {}
    for number in sorted(objs):
        offsets[number] = len(body)
        body += b"%d 0 obj\n" % number + objs[number] + b"\nendobj\n"
    size = len(objs) + 1
    xref_at = len(body)
    body += b"xref\n0 %d\n0000000000 65535 f \n" % size
    for number in range(1, size):
        body += b"%010d 00000 n \n" % offsets[number]
    body += b"trailer\n<< /Root 1 0 R /Size %d >>\nstartxref\n%d\n%%%%EOF\n" % (size, xref_at)
    target.write_bytes(body)


def _assert_raw_shape(path: Path, kind: str) -> None:
    from pypdf import PdfReader
    from pypdf.generic import IndirectObject, NullObject

    page = PdfReader(str(path), strict=False).pages[0]
    assert "/Contents" in page, f"{path.name}: the /Contents key must be present"
    raw = page.raw_get("/Contents")
    if kind == "null":
        assert isinstance(raw, NullObject), (path.name, raw)
    else:
        assert isinstance(raw, IndirectObject) and raw.idnum == 999, (path.name, raw)
        assert raw.get_object() is None or isinstance(raw.get_object(), NullObject)


@pytest.fixture(scope="module")
def fx(tmp_path_factory: pytest.TempPathFactory, corpus: Any) -> Path:
    import pikepdf

    root = tmp_path_factory.mktemp("pdf181-fixtures")
    for name in (
        "no_contents_page",
        "single_page",
        "multipage_text",
        "empty_contents_page",
        "shared_contents_pages",
        "stamp_source",
    ):
        shutil.copy(corpus.path(name), root / f"{name}.pdf")
    (root / "ss.pdf").write_bytes((root / "stamp_source.pdf").read_bytes())

    def titled(pdf: Any) -> None:
        pdf.docinfo["/Title"] = "T"

    nc = root / "no_contents_page.pdf"
    _pikepdf_variant(nc, root / "nc.pdf", titled)

    def mixed(pdf: Any) -> None:
        del pdf.pages[0].Contents
        del pdf.pages[2].Contents

    _pikepdf_variant(root / "multipage_text.pdf", root / "mixed.pdf", mixed)

    def set_contents(value: Any) -> Any:
        def mutate(pdf: Any) -> None:
            pdf.pages[0].Contents = value

        return mutate

    single = root / "single_page.pdf"
    _pikepdf_variant(single, root / "emptyarr.pdf", set_contents(pikepdf.Array([])))
    _pikepdf_variant(single, root / "cint.pdf", set_contents(5))
    _pikepdf_variant(single, root / "cdict.pdf", set_contents(pikepdf.Dictionary()))
    _pikepdf_variant(single, root / "cname.pdf", set_contents(pikepdf.Name.Foo))
    _pikepdf_variant(
        nc,
        root / "ncenc0.pdf",
        lambda _pdf: None,
        encryption=pikepdf.Encryption(user="", owner="o", R=6),
    )
    _pikepdf_variant(
        nc,
        root / "ncenc.pdf",
        lambda _pdf: None,
        encryption=pikepdf.Encryption(user="u", owner="o", R=6),
    )
    pw = root / "pw.txt"
    pw.write_text("u\n")
    pw.chmod(0o600)
    _raw_contents_variant(nc, root / "nullc.pdf", b"null")
    _raw_contents_variant(nc, root / "dang0.pdf", b"999 0 R")
    _assert_raw_shape(root / "nullc.pdf", "null")
    _assert_raw_shape(root / "dang0.pdf", "dangling")
    _indirect_null_contents(root / "indirect_null.pdf")
    whole = (root / "multipage_text.pdf").read_bytes()
    (root / "malformed.pdf").write_bytes(whole[: int(len(whole) * 0.6)])
    return root


# --------------------------------------------------------------------------- #
# Cells and runs
# --------------------------------------------------------------------------- #


@dataclass
class Run:
    rc: int
    out: str
    err: str

    @property
    def envelope(self) -> dict[str, Any]:
        loaded = json.loads(self.out)
        assert isinstance(loaded, dict)
        return loaded

    @property
    def warnings(self) -> list[str]:
        entries = self.envelope["warnings"]
        assert isinstance(entries, list)
        return entries

    @property
    def lines(self) -> list[str]:
        return [line for line in self.err.splitlines() if line.startswith(STDERR_PREFIX)]


@dataclass
class Cell:
    work: Path
    tmp: Path
    count: int = 0

    def fresh(self, stem: str) -> str:
        self.count += 1
        return f"{stem}-{self.count}.pdf"


class Cells:
    def __init__(self, factory: pytest.TempPathFactory, fixtures: Path) -> None:
        self.factory = factory
        self.fixtures = fixtures

    def new(self) -> Cell:
        base = self.factory.mktemp("c181")
        work = base / "w"
        shutil.copytree(self.fixtures, work)
        tmp = base / "t"
        tmp.mkdir()
        return Cell(work, tmp)


@pytest.fixture(scope="module")
def cells(tmp_path_factory: pytest.TempPathFactory, fx: Path) -> Cells:
    return Cells(tmp_path_factory, fx)


def verb_args(verb: str) -> list[str]:
    return ["--text", "W"] if verb == VERB_WATERMARK else ["--from", "ss.pdf"]


def drive(
    cell: Cell,
    verb: str,
    operand: str,
    *extra: str,
    dry: bool,
    out: str | None = None,
    fmt: str = "json",
    args: list[str] | None = None,
) -> Run:
    """One CLI run in *cell*. A dry run is bracketed by a whole-tree snapshot of the cell
    and its private TMPDIR: it must change nothing (AC8(b))."""
    target = out if out is not None else cell.fresh("dry-out" if dry else "real-out")
    argv = [
        *(["--dry-run"] if dry else []),
        verb,
        operand,
        *(args if args is not None else verb_args(verb)),
        *extra,
        "-O",
        target,
        "-o",
        fmt,
    ]
    before = snapshot(cell.work, cell.tmp) if dry else None
    done = run_cli(*argv, stdin="", cwd=cell.work, env={**os.environ, "TMPDIR": str(cell.tmp)})
    if before is not None:
        assert_unchanged(before, snapshot(cell.work, cell.tmp))
    return Run(done.returncode, done.stdout, done.stderr)


def page_count(path: Path) -> int:
    from pypdf import PdfReader

    return len(PdfReader(str(path), strict=False).pages)


#: fixture file -> (blank pages of the whole document, extra argv)
MATRIX_FIXTURES: Final[dict[str, tuple[tuple[int, ...], tuple[str, ...]]]] = {
    "no_contents_page.pdf": ((1,), ()),
    "mixed.pdf": ((1, 3), ()),
    "nullc.pdf": ((1,), ()),
    "dang0.pdf": ((1,), ()),
    "emptyarr.pdf": ((), ()),
    "empty_contents_page.pdf": ((), ()),
    "single_page.pdf": ((), ()),
    "shared_contents_pages.pdf": ((), ()),
    "ncenc0.pdf": ((1,), (ADO,)),
}


def _selections(count: int) -> list[tuple[tuple[str, ...], set[int]]]:
    found: list[tuple[tuple[str, ...], set[int]]] = [((), set(range(1, count + 1)))]
    if count >= 2:
        found.append((("--pages", "2"), {2}))
    if count >= 3:
        found.append((("--pages", "3,1"), {1, 3}))
    return found


@dataclass
class Pair:
    label: str
    dry: Run
    real: Run
    expected: tuple[int, ...] | None  # None on a refusal row


@pytest.fixture(scope="module")
def matrix(cells: Cells, fx: Path) -> list[Pair]:
    pairs: list[Pair] = []
    for verb in VERBS:
        for name, (blank, extra) in MATRIX_FIXTURES.items():
            for selection, selected in _selections(page_count(fx / name)):
                cell = cells.new()
                argv = (*selection, *extra)
                dry = drive(cell, verb, name, *argv, dry=True)
                real = drive(cell, verb, name, *argv, dry=False)
                expected = tuple(sorted(selected & set(blank)))
                pairs.append(Pair(f"{verb} {name} {' '.join(selection)}", dry, real, expected))
        refusals: list[tuple[str, str, tuple[str, ...], bool]] = [
            ("occupied", "nc.pdf", (), True),
            ("pages-9", "mixed.pdf", ("--pages", "9"), False),
            ("malformed", "malformed.pdf", (), False),
            ("enc-no-flag", "ncenc.pdf", (), False),
            ("enc-no-password", "ncenc.pdf", (ADO,), False),
        ]
        for label, operand, extra, occupy in refusals:
            cell = cells.new()
            names: list[str | None] = [None, None]
            if occupy:
                (cell.work / "taken.pdf").write_bytes((cell.work / "single_page.pdf").read_bytes())
                names = ["taken.pdf", "taken.pdf"]
            dry = drive(cell, verb, operand, *extra, dry=True, out=names[0])
            real = drive(cell, verb, operand, *extra, dry=False, out=names[1])
            pairs.append(Pair(f"{verb} refusal {label}", dry, real, None))
    return pairs


# --------------------------------------------------------------------------- #
# AC1 -- the ledger repro
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("verb", VERBS)
def test_ac1_ledger_repro(cells: Cells, verb: str) -> None:
    cell = cells.new()
    dry = drive(cell, verb, "nc.pdf", dry=True)
    real = drive(cell, verb, "nc.pdf", dry=False)
    expected = [BLANK((1,))]
    assert (dry.rc, real.rc) == (0, 0)
    assert dry.warnings == expected
    assert dry.lines == [STDERR_PREFIX + BLANK((1,))]
    assert (dry.warnings, dry.lines) == (real.warnings, real.lines)
    assert dry.envelope["schema_version"] == 1
    assert list(dry.envelope) == list(ENVELOPE_KEYS) == list(real.envelope)


# --------------------------------------------------------------------------- #
# AC2 -- the (dry, real) pair matrix
# --------------------------------------------------------------------------- #


def test_ac2_dry_real_pair_matrix(matrix: list[Pair]) -> None:
    ok_pairs = [pair for pair in matrix if pair.expected is not None]
    refused = [pair for pair in matrix if pair.expected is None]
    assert len(ok_pairs) >= 2 * 9
    assert len(refused) == 5 * 2
    for pair in ok_pairs:
        assert pair.expected is not None
        wanted = [BLANK(pair.expected)] if pair.expected else []
        assert (pair.dry.rc, pair.real.rc) == (0, 0), pair.label
        assert pair.real.warnings[: len(wanted)] == wanted, pair.label
        assert pair.dry.warnings == pair.real.warnings, pair.label
        assert pair.dry.lines == pair.real.lines, pair.label
        assert pair.dry.lines == [STDERR_PREFIX + entry for entry in pair.dry.warnings], pair.label
    for pair in refused:
        assert pair.dry.rc == pair.real.rc, pair.label
        assert pair.real.rc != 0, pair.label
        for run in (pair.dry, pair.real):
            assert run.out.count("blank page(s)") == 0, pair.label
            assert run.err.count("blank page(s)") == 0, pair.label
    # Not equal-everywhere: some cells carry BLANK, some do not.
    assert any(pair.expected for pair in ok_pairs)
    assert any(pair.expected == () for pair in ok_pairs)


# --------------------------------------------------------------------------- #
# AC3 -- decisive arms
# --------------------------------------------------------------------------- #


def _both(
    cells: Cells, verb: str, operand: str, *extra: str, args: list[str] | None = None
) -> tuple[Run, Run]:
    cell = cells.new()
    return (
        drive(cell, verb, operand, *extra, dry=True, args=args),
        drive(cell, verb, operand, *extra, dry=False, args=args),
    )


def test_ac3_decisive_arms(cells: Cells) -> None:
    # (a) --pages 2 on mixed: no BLANK in either mode (an unfiltered predictor gives (1, 3)).
    for dry, real in (_both(cells, v, "mixed.pdf", "--pages", "2") for v in VERBS):
        assert (dry.warnings, real.warnings) == ([], [])
        assert (dry.lines, real.lines) == ([], [])
    # (b) selection order and subset.
    dry, real = _both(cells, VERB_WATERMARK, "mixed.pdf", "--pages", "3,1")
    assert (dry.warnings, real.warnings) == ([BLANK((1, 3))], [BLANK((1, 3))])
    dry, real = _both(cells, VERB_STAMP, "mixed.pdf", "--pages", "2-3")
    assert (dry.warnings, real.warnings) == ([BLANK((3,))], [BLANK((3,))])
    assert dry.lines == real.lines == [STDERR_PREFIX + BLANK((3,))]
    # (c) a null and a dangling /Contents are blank; an empty array is not.
    for operand in ("nullc.pdf", "dang0.pdf"):
        for verb in VERBS:
            dry, real = _both(cells, verb, operand)
            assert (dry.warnings, real.warnings) == ([BLANK((1,))], [BLANK((1,))]), operand
    for verb in VERBS:
        dry, real = _both(cells, verb, "emptyarr.pdf")
        assert (dry.warnings, real.warnings) == ([], []), verb
    # (d) the --from operand is not the primary: a blank layer source onto a content page.
    dry, real = _both(cells, VERB_STAMP, "single_page.pdf", args=["--from", "nc.pdf"])
    assert (dry.rc, real.rc) == (0, 0)
    assert (dry.warnings, real.warnings) == ([], [])
    # (e) the occupied-target refusal never carries the line.
    for verb in VERBS:
        cell = cells.new()
        (cell.work / "nc-out.pdf").write_bytes((cell.work / "single_page.pdf").read_bytes())
        for dry_mode in (True, False):
            run = drive(cell, verb, "nc.pdf", dry=dry_mode, out="nc-out.pdf")
            assert run.rc == 5
            assert run.out.count(BLANK((1,))) == 0
            assert run.err.count(BLANK((1,))) == 0


# --------------------------------------------------------------------------- #
# AC4 -- order, formats and composition
# --------------------------------------------------------------------------- #


def test_ac4_order_formats_composition(
    cells: Cells, tmp_path_factory: pytest.TempPathFactory
) -> None:
    # (a) the BLANK entry comes first, before the --text warning.
    _, text_warning = _drawable_text("W☃")
    assert text_warning
    for mode_dry in (True, False):
        cell = cells.new()
        run = drive(cell, VERB_WATERMARK, "nc.pdf", dry=mode_dry, args=["--text", "W☃"])
        assert run.warnings == [BLANK((1,)), text_warning]
        assert run.lines == [STDERR_PREFIX + BLANK((1,)), STDERR_PREFIX + text_warning]
    # (b) with the carriage warning of a decrypted-output input.
    cell = cells.new()
    dry = drive(cell, VERB_WATERMARK, "ncenc0.pdf", ADO, dry=True)
    real = drive(cell, VERB_WATERMARK, "ncenc0.pdf", ADO, dry=False)
    assert real.warnings[0] == BLANK((1,))
    assert len(real.warnings) == 2
    assert dry.warnings == real.warnings
    assert dry.lines == real.lines
    # (c) the stderr lines are the same under every output format.
    cell = cells.new()
    json_lines = drive(cell, VERB_WATERMARK, "nc.pdf", dry=True).lines
    assert json_lines == [STDERR_PREFIX + BLANK((1,))]
    for fmt in ("ndjson", "table"):
        for mode_dry in (True, False):
            assert drive(cell, VERB_WATERMARK, "nc.pdf", dry=mode_dry, fmt=fmt).lines == json_lines
    # (d) alias-shaped (GR-009): L -> X on a second filesystem.
    primary = tmp_path_factory.mktemp("c181-alias")
    found = find_second_filesystem(primary)
    if found is None:
        if sys.platform == "linux":
            pytest.fail(LADDER_MESSAGE)
        pytest.skip(LADDER_MESSAGE)
    xroot = Path(tempfile.mkdtemp(dir=found[0], prefix="pdf181-xdev-"))
    try:
        work = primary / "w"
        shutil.copytree(cells.fixtures, work)
        tmp = primary / "t"
        tmp.mkdir()
        (work / "L").symlink_to(xroot)
        alias = Cell(work, tmp)
        for verb in VERBS:
            for mode_dry in (True, False):
                typed = f"L/{alias.fresh('alias')}"
                wanted = deg(work, typed)  # built BEFORE the run
                run = drive(alias, verb, "nc.pdf", dry=mode_dry, out=typed)
                assert run.warnings == [BLANK((1,)), wanted], (verb, mode_dry)
                # The writer prints its own line as it opens, so stderr order differs
                # from the envelope's; the set of lines is the same.
                assert sorted(run.lines) == sorted(
                    [STDERR_PREFIX + BLANK((1,)), STDERR_PREFIX + wanted]
                )
                canonical_name = f"{xroot}/{alias.fresh('canon')}"
                run = drive(alias, verb, "nc.pdf", dry=mode_dry, out=canonical_name)
                assert run.warnings == [BLANK((1,))], (verb, mode_dry)
    finally:
        shutil.rmtree(xroot, ignore_errors=True)


# --------------------------------------------------------------------------- #
# AC5 -- the X-89 residual, pinned (not closed; hand-up 1)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("verb", VERBS)
def test_ac5_x89_residual_is_pinned(
    cells: Cells, verb: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An input that needs a supplied password is never opened by a preview, so the
    preview omits the blank-page line the real run publishes (hand-up 1: recorded, not
    closed, not a README carve-out)."""
    cell = cells.new()
    extra = ("--password-file", "pw.txt", ADO)
    dry = drive(cell, verb, "ncenc.pdf", *extra, dry=True)
    real = drive(cell, verb, "ncenc.pdf", *extra, dry=False)
    assert (dry.rc, real.rc) == (0, 0)
    assert real.warnings[0] == BLANK((1,))
    assert len(real.warnings) == 3  # W-ENC, and PDF-196's line on what is not carried
    assert dry.warnings == real.warnings[1:]
    assert dry.lines == real.lines[1:]
    # In-process: the password file's read thunk is never called by the preview.
    import pdf_tooling.cli.main as main_module
    import pdf_tooling.cli.password as password_module
    from pdf_tooling.cli.common import reset_error_format

    reads: list[int] = []
    original = password_module._read_file

    def counting(*args: Any, **kwargs: Any) -> Any:
        reads.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(password_module, "_read_file", counting)
    argv = [
        "pdftooling",
        "--dry-run",
        verb,
        str(cell.work / "ncenc.pdf"),
        *verb_args(verb),
        "-O",
        str(cell.work / cell.fresh("inproc")),
        *extra[:1],
        str(cell.work / "pw.txt"),
        ADO,
        "-o",
        "json",
    ]
    monkeypatch.chdir(cell.work)
    monkeypatch.setattr(sys, "argv", argv)
    reset_error_format()
    with pytest.raises(SystemExit) as excinfo:
        main_module.main()
    captured = capsys.readouterr()
    assert int(excinfo.value.code or 0) == 0
    assert reads == []
    prefix = f"{cell.work}{os.sep}"
    in_process = [entry.replace(prefix, "") for entry in json.loads(captured.out)["warnings"]]
    assert in_process == dry.warnings


# --------------------------------------------------------------------------- #
# AC6 -- a non-stream /Contents: the dry run is unchanged
# --------------------------------------------------------------------------- #


#: (operand, selection) cells whose dry run must stay what it was before PDF-181.
AC6_CELLS: Final[list[tuple[str, tuple[str, ...]]]] = [
    ("cint.pdf", ()),
    ("cdict.pdf", ()),
    ("cname.pdf", ()),
    # Page 2's /Contents is a reference to a reference to null: reading it raises inside
    # pypdf, so the probe must treat that page as NOT blank instead of raising.
    ("indirect_null.pdf", ()),
    ("indirect_null.pdf", ("--pages", "1")),
]

#: sha256 of the dry stdout (``duration_ms`` masked) of the two ``indirect_null.pdf`` cells with
#: ``-O d.pdf``, measured at BASE (``b99a89f``, 2026-12-01, PDF-181 fix pass) from a ``git
#: archive`` copy of ``src/``. Equality, so the dry bytes stay exactly BASE's.
AC6_BASE_DRY_SHA: Final[dict[tuple[str, tuple[str, ...]], str]] = {
    ("watermark", ()): "866d13b36510905f22ecba0ec6b3db4031f12f7b9a2bb145a630248d37a60d4a",
    (
        "watermark",
        ("--pages", "1"),
    ): "866d13b36510905f22ecba0ec6b3db4031f12f7b9a2bb145a630248d37a60d4a",
    ("stamp", ()): "8fb28b73189bffa7b9ed03caf5e22097c1d1d9e09fcd2d386ac74b127d03c025",
    ("stamp", ("--pages", "1")): "8fb28b73189bffa7b9ed03caf5e22097c1d1d9e09fcd2d386ac74b127d03c025",
}


@pytest.mark.parametrize("verb", VERBS)
@pytest.mark.parametrize(("operand", "selection"), AC6_CELLS)
def test_ac6_non_stream_contents_dry_unchanged(
    cells: Cells, verb: str, operand: str, selection: tuple[str, ...]
) -> None:
    # The real run of these is a sibling defect (hand-up 2) and is not asserted.
    cell = cells.new()
    dry = drive(cell, verb, operand, *selection, dry=True, out="d.pdf")
    assert dry.rc == 0
    assert dry.err.count("Traceback") == 0
    assert dry.err == ""
    envelope = dry.envelope
    assert envelope["warnings"] == []
    assert [item["message"] for item in envelope["items"]] == [f"planned: {verb}"]
    assert [item["ok"] for item in envelope["items"]] == [True]
    pinned = AC6_BASE_DRY_SHA.get((verb, selection)) if operand == "indirect_null.pdf" else None
    if pinned is not None:
        masked = re.sub(r'"duration_ms": \d+', '"duration_ms": 0', dry.out)
        assert hashlib.sha256(masked.encode()).hexdigest() == pinned


# --------------------------------------------------------------------------- #
# AC7 -- one fact, one wording
# --------------------------------------------------------------------------- #


def test_ac7a_the_probe_fact_equals_the_real_composite_outcome(fx: Path) -> None:
    from pdf_tooling.ports.structure import require_composite

    engine = require_composite()
    layer = (fx / "ss.pdf").read_bytes()
    names = [*MATRIX_FIXTURES, "multipage_text.pdf"]
    for name in names:
        with engine.open_document(fx / name, password=None) as document:
            count = document.page_count
            read = document.pages_without_content_stream()
            writer = engine.new_writer()
            writer.append_pages(document, list(range(1, count + 1)))
            outcome = engine.composite_layer(
                writer, layer=layer, pages=list(range(1, count + 1)), position="overlay"
            )
        assert read == tuple(outcome.blank_pages), name
        assert read == MATRIX_FIXTURES.get(name, ((), ()))[0], name


def _innermost_function(tree: ast.AST) -> dict[ast.AST, str]:
    owner: dict[ast.AST, str] = {}

    def visit(node: ast.AST, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                visit(child, f"{scope}.{child.name}" if scope else child.name)
            elif isinstance(child, ast.ClassDef):
                visit(child, f"{scope}.{child.name}" if scope else child.name)
            else:
                owner[child] = scope
                visit(child, scope)

    visit(tree, "")
    return owner


def _scan_source() -> list[tuple[str, ast.AST, str]]:
    found: list[tuple[str, ast.AST, str]] = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        owner = _innermost_function(tree)
        for node, scope in owner.items():
            found.append((f"{path.relative_to(SRC).as_posix()}::{scope}", node, scope))
    return found


def test_ac7_one_fact_one_wording() -> None:
    literal = "blank page(s) with no content stream"
    scanned = _scan_source()
    holders = sorted(
        {
            where
            for where, node, _ in scanned
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and literal in node.value
        }
    )
    assert holders == ["ops/overlay.py::_blank_warning"]
    callers = sorted(
        {
            where
            for where, node, _ in scanned
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_blank_warning"
        }
    )
    assert callers == [
        "ops/overlay.py::_dry_run_result",
        "ops/overlay.py::stamp_run",
        "ops/overlay.py::watermark_run",
    ]
    probe_callers = sorted(
        {
            where
            for where, node, _ in scanned
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "pages_without_content_stream"
        }
    )
    assert probe_callers == ["ops/document_password.py::DryOpenProbe.__call__"]


# --------------------------------------------------------------------------- #
# AC8 -- no second open, no secret, no write
# --------------------------------------------------------------------------- #


def _in_process_dry(verb: str, work: Path) -> Any:
    from pdf_tooling.ops import overlay as overlay_ops
    from pdf_tooling.safety.policy import SafetyPolicy

    policy = SafetyPolicy(
        dry_run=True,
        force=False,
        in_place=False,
        backup=True,
        assume_yes=False,
        is_tty=False,
        threads=1,
    )
    target = work / "o.pdf"
    if verb == VERB_WATERMARK:
        return overlay_ops.watermark_run(
            work / "nc.pdf",
            text="W",
            pages_spec=None,
            position="center",
            font_size=48.0,
            color=(0.5, 0.5, 0.5),
            opacity=0.3,
            rotate_deg=0.0,
            output=target,
            in_place=False,
            policy=policy,
        )
    return overlay_ops.stamp_run(
        work / "nc.pdf",
        from_path=work / "ss.pdf",
        from_page=1,
        pages_spec=None,
        position="center",
        output=target,
        in_place=False,
        policy=policy,
    )


@pytest.mark.parametrize(("verb", "opens"), [(VERB_WATERMARK, 1), (VERB_STAMP, 2)])
def test_ac8_one_open_no_write(
    cells: Cells, verb: str, opens: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pdf_tooling.adapters.pypdf_structure import PypdfOpenDocument

    cell = cells.new()
    entered: list[int] = []
    real_enter = PypdfOpenDocument.__enter__

    def counting(self: Any) -> Any:
        entered.append(1)
        return real_enter(self)

    monkeypatch.setattr(PypdfOpenDocument, "__enter__", counting)
    before = snapshot(cell.work, cell.tmp)
    result = _in_process_dry(verb, cell.work)
    assert len(entered) == opens
    assert list(result.warnings) == [BLANK((1,))]
    assert_unchanged(before, snapshot(cell.work, cell.tmp))


# --------------------------------------------------------------------------- #
# AC9 -- a dry run with nothing blank is unchanged
# --------------------------------------------------------------------------- #


def test_ac9_no_blank_no_change(matrix: list[Pair]) -> None:
    quiet = [
        pair for pair in matrix if pair.expected is not None and BLANK_FREE(pair.real.warnings)
    ]
    assert len(quiet) >= 2 * 4
    for pair in quiet:
        assert pair.dry.warnings == pair.real.warnings, pair.label
        assert pair.dry.lines == pair.real.lines, pair.label
        assert pair.dry.rc == pair.real.rc == 0, pair.label


def BLANK_FREE(entries: list[str]) -> bool:  # noqa: N802
    return [
        entry for entry in entries if entry.startswith("blank page(s) with no content stream")
    ] == []
