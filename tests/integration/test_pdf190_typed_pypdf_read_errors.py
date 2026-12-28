"""PDF-190 -- a file pypdf refuses ends in the typed error, not a traceback, in three functions.

``downsample_images``, the ``composite_layer`` page loop and ``pages_without_content_stream``.
The image pass also reads every image size 1.5.0 read, and refuses the ones it refused (``B-629``).
pypdf's other reads can still let a ``PyPdfError`` out raw (``B-625``). To extend the guard when
one is fixed, add its function to ``ALLOWED`` and its reads to ``SEAMS``.
"""

from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import zlib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Final, NamedTuple

import pikepdf
import PIL.Image
import pypdf
import pypdf.generic
import pytest
from pypdf._page import ImageFile, PageObject
from pypdf.errors import PyPdfError
from pypdf.generic import ContentStream

from pdf_tooling.adapters import pypdf_structure
from pdf_tooling.errors import FailureError
from pdf_tooling.ports.structure import require_composite, require_image_pass
from pdf_tooling.secret import Secret

MODES: Final[tuple[str, ...]] = ("downsample", "recompress")

# --------------------------------------------------------------------------- #
# Fixtures: raw bytes, because no PDF library writes these shapes
# --------------------------------------------------------------------------- #

_CATALOG: Final[bytes] = b"<</Type/Catalog/Pages 2 0 R>>"
_PAGES: Final[bytes] = b"<</Type/Pages/Kids[3 0 R]/Count 1>>"


def _stream(data: bytes, extra: bytes = b"", length: bytes | None = None) -> bytes:
    size = b"%d" % len(data) if length is None else length
    return b"<<" + extra + b"/Length " + size + b">>\nstream\n" + data + b"\nendstream"


def _page(contents: bytes, resources: bytes = b"") -> bytes:
    return (
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents "
        + contents
        + b"/Resources<<"
        + resources
        + b">>>>"
    )


def _pdf(*bodies: bytes, trailer: bytes = b"") -> bytes:
    out = bytearray(b"%PDF-1.7\n")
    offsets = []
    for number, body in enumerate(bodies, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    start, size = len(out), len(bodies) + 1
    out += b"xref\n0 %d\n0000000000 65535 f \n" % size
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<</Size %d/Root 1 0 R" % size + trailer
    out += b">>\nstartxref\n%d\n%%%%EOF\n" % start
    return bytes(out)


_IMAGE_HEAD: Final[bytes] = (
    b"/Type/XObject/Subtype/Image/Width 16/Height 16"
    b"/ColorSpace/DeviceRGB/BitsPerComponent 8/Filter/FlateDecode"
)


def _image(samples: bytes, head: bytes = _IMAGE_HEAD) -> bytes:
    """One page that draws a 16x16 RGB Flate image holding *samples*."""
    draw = _stream(b"q 100 0 0 100 0 0 cm /Im0 Do Q")
    page = _page(b"4 0 R", b"/XObject<</Im0 5 0 R>>")
    return _pdf(_CATALOG, _PAGES, page, draw, _stream(zlib.compress(samples), head))


#: Two pages that share one content stream, with one image.
SHARED: Final[bytes] = _pdf(
    _CATALOG,
    b"<</Type/Pages/Kids[3 0 R 4 0 R]/Count 2>>",
    *[_page(b"5 0 R", b"/XObject<</Im0 6 0 R>>")] * 2,
    _stream(b"q 100 0 0 100 0 0 cm /Im0 Do Q"),
    _stream(zlib.compress(b"\x80" * 768), _IMAGE_HEAD),
)


def build(root: Path) -> None:
    text = _stream(b"q Q")
    many = _pdf(_CATALOG, _PAGES, _page(b"[" + b"4 0 R " * 10_001 + b"]"), text)
    (root / "good.pdf").write_bytes(_image(b"\x80" * 768))
    (root / "empty.pdf").write_bytes(_image(b""))  # EmptyImageDataError
    # ZeroDivisionError, NotImplementedError, and DependencyError: no `jbig2dec` on PATH.
    for name, old, new in (
        ("width0", b"/Width 16", b"/Width 0"),
        ("filter", b"/FlateDecode", b"/Nope"),
        ("jbig2", b"/FlateDecode", b"/JBIG2Decode"),
    ):
        (root / f"{name}.pdf").write_bytes(_image(b"x", _IMAGE_HEAD.replace(old, new)))
    unknown = _stream(b"q Q", b"/Filter/Nope")  # the unknown filter, on the page content
    (root / "textfilter.pdf").write_bytes(_pdf(_CATALOG, _PAGES, _page(b"4 0 R"), unknown))
    # AttributeError and RecursionError while the file is copied, AttributeError on opening it.
    page = _page(b"4 0 R")
    linked = _pdf(_CATALOG, _PAGES, page[:-2] + b"/Annots[null]>>", text)
    (root / "annot.pdf").write_bytes(linked)
    names = b"<</Type/Catalog/Pages 2 0 R/Names<</Dests<</Kids[<<>>]>>>>>>"
    (root / "names.pdf").write_bytes(_pdf(names, _PAGES, page, text))
    (root / "prev.pdf").write_bytes(_pdf(_CATALOG, _PAGES, page, text, trailer=b"/Prev 99 0 R"))
    (root / "many.pdf").write_bytes(many)  # LimitReachedError: 10,001 content streams
    loop = _stream(b"q Q", length=b"4 0 R")  # LimitReachedError: /Length names its own stream
    (root / "loop.pdf").write_bytes(_pdf(_CATALOG, _PAGES, _page(b"4 0 R"), loop))
    chain = [b"<</Type/Pages/Kids[%d 0 R]/Count 1>>" % (n + 3) for n in range(102)]
    (root / "deep.pdf").write_bytes(_pdf(_CATALOG, *chain, _page(b"105 0 R"), text))


def lock(root: Path) -> None:
    with pikepdf.open(root / "good.pdf") as pdf:
        pdf.save(root / "locked.pdf", encryption=pikepdf.Encryption(user="u", owner="o", R=6))


# --------------------------------------------------------------------------- #
# AC1/AC2 -- the (dry, real) matrix
# --------------------------------------------------------------------------- #

OK: Final = (0, "ok")
BAD: Final = (1, "failure")
BATCH: Final = (1, "items 1,0")
ADO: Final = "--allow-decrypted-output"
_IMAGES: Final = {mode: ["compress", "IN", "--images", mode] for mode in (*MODES, "keep")}
_MARK: Final = ["watermark", "IN", "--text", "W"]
_STAMP: Final = ["stamp", "IN", "--from", "good.pdf"]
_FROM: Final = ["stamp", "good.pdf", "--from", "IN"]


#: Files on which pypdf raises an error from outside ``PyPdfError``.
NOT_PYPDF: Final[tuple[str, ...]] = (
    *("width0", "filter", "textfilter", "jbig2"),  # at the image read
    *("annot", "names"),  # at the copy
    "prev",  # on opening the file
)


def _rows() -> Iterator[tuple[str, list[str], str, tuple[Any, Any]]]:
    """``(id, argv, IN, (dry, real))``."""
    for mode in MODES:
        for name in ("empty", "many", "loop", "deep", *NOT_PYPDF):
            yield f"compress-{mode}-{name}", _IMAGES[mode], name, (BAD, BAD)
        for name in ("empty", "many", "loop", "deep", "jbig2"):
            argv = ["compress", "IN", "good.pdf", "--images", mode, "--out-dir", "out"]
            yield f"batch-{mode}-{name}", argv, name, (BATCH, BATCH)
        yield f"compress-{mode}-good", _IMAGES[mode], "good", (OK, OK)
    for name in ("empty", "many", "loop", *NOT_PYPDF):
        yield f"compress-keep-{name}", _IMAGES["keep"], name, (OK, OK)
    for label, argv in (("watermark", _MARK), ("stamp", _STAMP), ("stamp-from", _FROM)):
        # The preview does not decode page content, so it cannot see this one.
        yield f"{label}-many", argv, "many", (OK, BAD)
        yield f"{label}-empty", argv, "empty", (OK, OK)
    for label, argv in (
        ("compress", _IMAGES["recompress"]),
        ("watermark", _MARK),
        ("stamp", _STAMP),
    ):
        yield f"{label}-usage", [*argv, "--pages", "0"], "good", ((2, "usage"), (2, "usage"))
        yield f"{label}-missing", argv, "absent", ((4, "no_input"), (4, "no_input"))
        yield f"{label}-exists", [*argv, "-O", "good.pdf"], "many", ((5, "items 5"), (5, "refused"))
        yield f"{label}-locked", [*argv, ADO], "locked", ((6, "items 6"), (6, "auth"))


ROWS: Final = {row[0]: row[1:] for row in _rows()}


_SHELL: Final = """
import contextlib, json, os, sys, tempfile, traceback
import pypdf
from pdf_tooling.cli.main import main
CODE = compile("main()", "<module>", "exec")
def run_code():  # `main` starts as many calls deep as with `python -m pdf_tooling`
    exec(CODE)
questions, answers = os.fdopen(os.dup(0)), os.fdopen(os.dup(1), "w")
os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
environ, levels = dict(os.environ), {}
for question in questions:
    argv, cwd, extra, settings = json.loads(question)
    os.environ.clear()
    os.environ.update(environ, **extra)
    os.chdir(cwd)
    sys.argv = ["pdf_tooling", *argv]
    out, err = tempfile.TemporaryFile(), tempfile.TemporaryFile()
    os.dup2(out.fileno(), 1)
    os.dup2(err.fileno(), 2)
    code = 0
    try:
        with pypdf.apply_configuration(**settings) if settings else contextlib.nullcontext():
            run_code()
    except SystemExit as end:
        code = end.code or 0
    except BaseException:
        code = 1
        traceback.print_exc()
    sys.stdout.flush()
    sys.stderr.flush()
    texts = []
    for file in (out, err):
        file.seek(0)
        texts.append(file.read().decode("utf-8", "replace"))
        file.close()
    print(json.dumps([code, *texts]), file=answers, flush=True)
"""


class Shell:
    """Runs one command after another in one child process: starting Python for each took most
    of the time of these two modules. The child has no ``jbig2dec`` on its ``PATH``."""

    def __init__(self) -> None:
        self._child: subprocess.Popen[str] | None = None

    def __call__(
        self, argv: list[str], cwd: Path, **settings: int
    ) -> subprocess.CompletedProcess[str]:
        """*settings* are pypdf's, for this command only."""
        if self._child is None:
            env = {k: v for k, v in os.environ.items() if not k.startswith("PDF_TOOLING_")}
            self._child = subprocess.Popen(
                [sys.executable, "-P", "-c", _SHELL],
                env={**env, "PATH": os.devnull, "NO_COLOR": "1"},
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
        child = self._child
        assert child.stdin is not None and child.stdout is not None
        child.stdin.write(json.dumps([argv, str(cwd), {"HOME": str(cwd)}, settings]) + "\n")
        child.stdin.flush()
        answer = child.stdout.readline()
        if not answer:
            self._child = None
            raise AssertionError(f"the command ended the child process: {child.wait()}")
        code, out, err = json.loads(answer)
        return subprocess.CompletedProcess(argv, code, out, err)

    def close(self) -> None:
        if self._child is not None:
            self._child.communicate()  # it ends by itself, so its coverage is saved


@pytest.fixture(scope="module")
def shell() -> Iterator[Shell]:
    commands = Shell()
    yield commands
    commands.close()


class Cell(NamedTuple):
    outcome: tuple[int, str]
    message: str
    outputs: tuple[str, ...]
    stderr: str


def _mask(message: str) -> str:
    """Two parts of a message that differ per process, not per file.

    pypdf prints ``id(reader)`` inside an ``IndirectObject`` repr. Python adds, for example,
    "in comparison" to a ``RecursionError``, depending on where it reached the limit.
    """
    message = re.sub(r"(maximum recursion depth exceeded).*", r"\1", message)
    return re.sub(r"(IndirectObject\(\d+, \d+, )\d+", r"\1_", message)


def _run(shell: Shell, argv: list[str], name: str, dry: bool, work: Path) -> Cell:
    work.mkdir()
    build(work)
    if name == "locked":
        lock(work)
    before = set(work.rglob("*"))
    args = [f"{name}.pdf" if arg == "IN" else arg for arg in argv]
    if "-O" not in args and "--out-dir" not in args:
        args += ["-O", "out.pdf"]
    flags = ["--dry-run"] if dry else []
    done = shell([args[0], *flags, "-o", "json", *args[1:]], work)
    new = tuple(sorted(p.name for p in set(work.rglob("*")) - before if p.is_file()))
    if not done.stdout:
        return Cell((done.returncode, "traceback"), "", new, done.stderr)
    payload = json.loads(done.stdout)
    if error := payload.get("error"):
        return Cell((done.returncode, error["kind"]), _mask(error["message"]), new, done.stderr)
    codes = [item["exit_code"] for item in payload["items"]]
    label = "ok" if codes == [0] else "items " + ",".join(map(str, codes))
    return Cell((done.returncode, label), _mask(payload["items"][0]["message"]), new, done.stderr)


@pytest.mark.parametrize("row", sorted(ROWS))
def test_ac1_dry_real_matrix(shell: Shell, tmp_path: Path, row: str) -> None:
    argv, name, (want_dry, want_real) = ROWS[row]
    dry = _run(shell, argv, name, True, tmp_path / "dry")
    real = _run(shell, argv, name, False, tmp_path / "real")
    assert (dry.outcome, real.outcome) == (want_dry, want_real), dry.stderr + real.stderr
    assert dry.outputs == ()
    assert real.outputs == {OK: ("out.pdf",), BATCH: ("good.pdf",)}.get(want_real, ())
    if want_real in (BAD, BATCH):
        assert real.message.startswith("could not read PDF: ")
        # The preview stops earlier on a page tree that is too deep, with its own message.
        if want_dry == want_real and not row.endswith("-deep"):
            assert dry.message == real.message
    if name == "jbig2" and want_real != OK:
        assert "jbig2dec" in real.message


@pytest.mark.parametrize("argv", [_MARK, _STAMP], ids=["watermark", "stamp"])
def test_ac1_preview_of_a_page_that_cannot_be_copied(
    shell: Shell, tmp_path: Path, argv: list[str]
) -> None:
    """The preview only: the real run still ends in ``append_pages``'s traceback (``B-625``)."""
    dry = _run(shell, argv, "loop", True, tmp_path / "dry")
    assert dry.outcome == BAD, dry.stderr
    assert dry.message.startswith("could not read PDF: ")


# --------------------------------------------------------------------------- #
# AC2/AC3 -- every read in the three functions, every pypdf error class
# --------------------------------------------------------------------------- #


class _AddedByAFuturePypdf(PyPdfError):
    """Stands for a class this pypdf does not have."""


#: Read from the installed pypdf, so a class it adds later is covered without an edit.
CLASSES: Final[tuple[type[PyPdfError], ...]] = (PyPdfError, *PyPdfError.__subclasses__())


def _image_pass(source: Path) -> Callable[[], object]:
    data = source.read_bytes()
    return lambda: require_image_pass().downsample_images(
        data, mode="downsample", pages=None, dpi=1.0, quality=80
    )


def _locked_image_pass(source: Path) -> Callable[[], object]:
    build(source.parent)
    lock(source.parent)
    data = (source.parent / "locked.pdf").read_bytes()
    return lambda: require_image_pass().downsample_images(
        data,
        mode="downsample",
        pages=None,
        dpi=1.0,
        quality=80,
        password=Secret("u", source="prompt"),
    )


def _composite(source: Path) -> Callable[[], object]:
    engine = require_composite()
    writer = engine.new_writer()
    with engine.open_document(source) as document:
        writer.append_pages(document, [1, 2])
    layer = source.read_bytes()
    return lambda: engine.composite_layer(writer, layer=layer, pages=[1, 2], position="overlay")


def _preview(source: Path) -> Callable[[], object]:
    def call() -> object:
        with require_composite().open_document(source) as document:
            return document.pages_without_content_stream()

    return call


#: Every read, by function: ``(owner, attribute, is a property)``.
_Seam = tuple[object, str, bool]
SEAMS: Final[dict[Callable[[Path], Callable[[], object]], tuple[_Seam, ...]]] = {
    _image_pass: (
        (pypdf.PdfReader, "__init__", False),
        (pypdf.PdfWriter, "append", False),
        (pypdf_structure, "_donor_id_array", False),
        (pypdf.PdfWriter, "pages", True),
        (PageObject, "mediabox", True),
        (PageObject, "images", True),
    ),
    # The unlock helper's own read: it needs a locked file.
    _locked_image_pass: ((pypdf.PdfReader, "decrypt", False),),
    _composite: (
        (PageObject, "get_contents", False),
        (ContentStream, "get_data", False),
        (PageObject, "merge_page", False),
    ),
    _preview: ((pypdf.generic, "is_null_or_none", False),),
}


def _plant(monkeypatch: pytest.MonkeyPatch, seam: _Seam, error: BaseException) -> None:
    pypdf_structure._reader_class()  # reads the signature of the real `PdfReader.__init__`
    owner, name, is_property = seam

    def boom(*_args: object, **_kwargs: object) -> object:
        raise error

    monkeypatch.setattr(owner, name, property(boom) if is_property else boom)


@pytest.mark.parametrize("error", CLASSES, ids=lambda cls: cls.__name__)
@pytest.mark.parametrize(
    ("prepare", "seam"),
    [(prepare, seam) for prepare, seams in SEAMS.items() for seam in seams],
    ids=lambda value: value[1] if isinstance(value, tuple) else value.__name__.strip("_"),
)
def test_ac2_ac3_every_read_types_every_pypdf_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prepare: Callable[[Path], Callable[[], object]],
    seam: _Seam,
    error: type[PyPdfError],
) -> None:
    source = tmp_path / "shared.pdf"
    source.write_bytes(SHARED)
    call = prepare(source)
    call()  # unplanted, the same call succeeds
    call = prepare(source)
    _plant(monkeypatch, seam, error("planted"))
    with pytest.raises(FailureError, match=r"^could not read PDF: planted$") as caught:
        call()
    assert type(caught.value.__cause__) is error
    # Only the preview knows which file it is: a composited page can come from either one.
    assert caught.value.path == (str(source) if prepare is _preview else None)


class _NotPypdfs(Exception):
    """Stands for an error of any other class: pypdf's surprise, or this product's own bug."""


#: The three reads that run only pypdf code; no other code shares their ``except Exception``.
_BROAD: Final[tuple[str, ...]] = ("__init__", "append", "images")


@pytest.mark.parametrize("name", _BROAD)
@pytest.mark.parametrize(("text", "shown"), [("planted", "planted"), ("", "_NotPypdfs")])
def test_ac3_a_broad_guard_types_an_error_of_any_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, shown: str, name: str
) -> None:
    (tmp_path / "shared.pdf").write_bytes(SHARED)
    call = _image_pass(tmp_path / "shared.pdf")
    error = _NotPypdfs(text)
    _plant(monkeypatch, next(seam for seam in SEAMS[_image_pass] if seam[1] == name), error)
    with pytest.raises(FailureError, match=rf"^could not read PDF: {shown}$") as caught:
        call()
    assert caught.value.__cause__ is error


#: The broad guards, with the second step of ``page.images``: decoding one image.
_INTERRUPTED: Final[tuple[_Seam, ...]] = (
    *(seam for seam in SEAMS[_image_pass] if seam[1] in _BROAD),
    (PIL.Image, "open", False),
)


@pytest.mark.parametrize("seam", _INTERRUPTED, ids=lambda seam: seam[1])
def test_ac2_an_interrupt_gets_out_of_a_broad_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam: _Seam
) -> None:
    (tmp_path / "shared.pdf").write_bytes(SHARED)
    call = _image_pass(tmp_path / "shared.pdf")
    _plant(monkeypatch, seam, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        call()


#: Everything else ``downsample_images`` runs: the /ID helpers, its other reads, the
#: re-encode and the write. The unlock helper needs a locked file, so it is added below.
_ELSEWHERE: Final[tuple[_Seam, ...]] = (
    *(seam for seam in SEAMS[_image_pass] if seam[1] not in _BROAD),
    (pypdf_structure, "_file_ids_attr", False),
    (pypdf_structure, "_image_buffer_limit", False),
    (pypdf_structure, "_should_skip_image", False),
    (PIL.Image.Image, "resize", False),
    (ImageFile, "replace", False),
    (pypdf_structure, "_finish_identifiers", False),
    (pypdf.PdfWriter, "write", False),
)


@pytest.mark.parametrize(
    ("prepare", "seam"),
    [(_image_pass, seam) for seam in _ELSEWHERE]
    + [(_locked_image_pass, (pypdf_structure, "_unlock_with_password", False))]
    + [
        (prepare, seam)
        for prepare in (_locked_image_pass, _composite, _preview)
        for seam in SEAMS[prepare]
    ],
    ids=lambda value: value[1] if isinstance(value, tuple) else value.__name__.strip("_"),
)
def test_ac2_an_error_of_our_own_comes_out_raw(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prepare: Callable[[Path], Callable[[], object]],
    seam: _Seam,
) -> None:
    (tmp_path / "shared.pdf").write_bytes(SHARED)
    call = prepare(tmp_path / "shared.pdf")
    _plant(monkeypatch, seam, _NotPypdfs("planted"))
    with pytest.raises(_NotPypdfs, match="^planted$"):
        call()


#: Attributes that make pypdf resolve or decode part of a file.
READS: Final[frozenset[str]] = frozenset(
    "PdfReader add_page annotations append clone cropbox data decrypt extract_text get_contents "
    "get_data get_object images mediabox merge_page metadata outline pages root_object trailer "
    "xmp_metadata".split()
)
CATCHES_ALL: Final[frozenset[str]] = frozenset({"PyPdfError", "Exception", "BaseException"})

#: The three functions, one's image helper, and the reads each makes outside a guard on purpose.
ALLOWED: Final[dict[str, set[str]]] = {
    "downsample_images": set(),
    "_read_page_images": set(),
    # The layer is a PDF the product has just written; the page list is already in memory.
    "composite_layer": {"PdfReader", "pages"},
    # `__enter__` has already read the page list.
    "pages_without_content_stream": {"pages"},
}


def _key(node: ast.AST) -> str:
    """The ``/Key`` that ``x["/Key"]`` or ``x.get("/Key")`` looks up, or an empty string."""
    looked_up: ast.AST | None = None
    if isinstance(node, ast.Subscript):
        looked_up = node.slice
    elif isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "get" and node.args:
        looked_up = node.args[0]
    value = getattr(looked_up, "value", "")
    return value if isinstance(value, str) and value.startswith("/") else ""


def _unguarded(function: ast.FunctionDef) -> set[str]:
    """The reads outside every ``try`` that catches ``PyPdfError`` or wider."""
    found: set[str] = set()

    def visit(node: ast.AST, guarded: bool) -> None:
        if isinstance(node, ast.Try):
            caught = {
                getattr(part, "id", "")
                for handler in node.handlers
                for part in ast.walk(handler.type or ast.Name("BaseException"))
            }
            for statement in node.body:
                visit(statement, guarded or bool(caught & CATCHES_ALL))
            for other in (*node.handlers, *node.orelse, *node.finalbody):
                visit(other, guarded)
            return
        if not guarded:
            if key := _key(node):
                found.add(key)
            elif isinstance(node, ast.Name) and (node.id, type(node.ctx)) == (
                "PdfReader",
                ast.Load,
            ):
                found.add(node.id)
            elif isinstance(node, ast.Attribute) and node.attr in READS:
                if node.attr != "append" or ast.unparse(node) == "writer.append":
                    found.add(node.attr)
        for child in ast.iter_child_nodes(node):
            visit(child, guarded)

    for statement in function.body:
        visit(statement, False)
    return found


def test_ac2_no_read_in_the_three_functions_is_left_unguarded() -> None:
    tree = ast.parse(Path(pypdf_structure.__file__).read_text(encoding="utf-8"))
    functions = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    assert {name: _unguarded(functions[name]) for name in ALLOWED} == ALLOWED


# --------------------------------------------------------------------------- #
# AC8/AC9 -- image sizes: what 1.5.0 read is read, what it refused is refused
# --------------------------------------------------------------------------- #

_LIMIT: Final[int] = pypdf.get_configuration().image_maximum_buffer_size
_JPEG: Final[bytes] = b"/DCTDecode"
_FLATE: Final[bytes] = b"/FlateDecode"


def _picture(
    size: tuple[int, int], space: bytes, bits: int, name: bytes, data: bytes, more: bytes = b""
) -> bytes:
    head = b"/Type/XObject/Subtype/Image/Width %d/Height %d/ColorSpace" % size
    return _stream(data, head + space + b"/BitsPerComponent %d/Filter" % bits + name + more)


def _drawn(*bodies: bytes) -> bytes:
    """One page that draws object 5, the first of *bodies*."""
    page = _page(b"4 0 R", b"/XObject<</Im0 5 0 R>>")
    return _pdf(_CATALOG, _PAGES, page, _stream(b"q 612 0 0 792 0 0 cm /Im0 Do Q"), *bodies)


def _jpeg(size: tuple[int, int]) -> bytes:
    buffer = io.BytesIO()
    PIL.Image.new("RGB", size, (200, 120, 40)).save(buffer, "JPEG")
    return buffer.getvalue()


def _large(name: str) -> bytes:
    """A valid image just over the size at which pypdf's default limit stops it."""
    size = (5100, 3760)  # 19.2 megapixels at 4 bytes each
    if name == "fax":  # 75.1 megapixels at 1 byte each; a white Group 4 line is one set bit
        parms = b"/DecodeParms<</K -1/Columns 10000/Rows 7512>>"
        fax = _picture((10_000, 7512), b"/DeviceGray", 1, b"/CCITTFaxDecode", b"\xff" * 939, parms)
        return _drawn(fax)
    if name == "flate":
        samples = zlib.compress(bytes(size[0] * size[1] * 3))
        return _drawn(_picture(size, b"/DeviceRGB", 8, _FLATE, samples))
    if name == "jpeg":
        return _drawn(_picture(size, b"/DeviceRGB", 8, _JPEG, _jpeg(size)))
    mask = _picture(size, b"/DeviceGray", 8, _FLATE, zlib.compress(bytes(size[0] * size[1])))
    return _drawn(_picture(size, b"/DeviceRGB", 8, _JPEG, _jpeg(size), b"/SMask 6 0 R"), mask)


#: One byte of data that declares 76 million 2-bit samples. With a higher limit pypdf
#: allocates them all and unpacks them in a Python loop.
_HOLLOW: Final[bytes] = _picture((10_000, 7600), b"/DeviceGray", 2, _FLATE, zlib.compress(b"x"))
CRAFTED: Final[dict[str, bytes]] = {
    "raw": _drawn(_HOLLOW),
    "mask-of-a-jpeg": _drawn(
        _picture((16, 16), b"/DeviceRGB", 8, _JPEG, _jpeg((16, 16)), b"/SMask 6 0 R"), _HOLLOW
    ),
}


def _image_counts(data: bytes, mode: str) -> tuple[int, int]:
    # 595 dpi shrinks the large images only to 5057 pixels wide, still over the default limit.
    outcome = require_image_pass().downsample_images(
        data, mode=mode, pages=None, dpi=595.0, quality=75
    )
    return outcome.images_transformed, outcome.images_skipped


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("name", "counts"),
    [("jpeg", (1, 0)), ("flate", (1, 0)), ("fax", (0, 1)), ("jpeg-with-mask", (0, 1))],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_ac8_a_large_valid_image_is_read(name: str, counts: tuple[int, int], mode: str) -> None:
    assert _image_counts(_large(name), mode) == counts
    assert pypdf.get_configuration().image_maximum_buffer_size == _LIMIT


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", CRAFTED)
def test_ac9_a_large_size_without_the_data_is_refused(name: str, mode: str) -> None:
    with pytest.raises(FailureError, match=rf" 76000000 exceeds limit of {_LIMIT}\b"):
        _image_counts(CRAFTED[name], mode)
    assert pypdf.get_configuration().image_maximum_buffer_size == _LIMIT


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("dry", [True, False], ids=["dry", "real"])
def test_ac8_ac9_a_threaded_batch(shell: Shell, tmp_path: Path, mode: str, dry: bool) -> None:
    (tmp_path / "large.pdf").write_bytes(_large("jpeg"))
    (tmp_path / "crafted.pdf").write_bytes(CRAFTED["raw"])
    argv = ["compress", str(tmp_path / "large.pdf"), str(tmp_path / "crafted.pdf"), "good.pdf"]
    argv += ["--images", mode, "--threads", "4", "--out-dir", "out"]
    cell = _run(shell, argv, "good", dry, tmp_path / "work")
    assert cell.outcome == (1, "items 0,1,0"), cell.stderr
    assert cell.outputs == (() if dry else ("good.pdf", "large.pdf"))


@pytest.mark.parametrize("mode", MODES)
def test_ac9_a_soft_mask_that_names_itself_ends(tmp_path: Path, mode: str) -> None:
    """A process of its own with a time limit: a walk along the masks that does not stop fails
    the test and does not hang it."""
    image = _picture((16, 16), b"/DeviceRGB", 8, _FLATE, zlib.compress(bytes(768)), b"/SMask 5 0 R")
    (tmp_path / "self.pdf").write_bytes(_drawn(image))
    argv = ["compress", "self.pdf", "--images", mode, "-O", "out.pdf"]
    env = {k: v for k, v in os.environ.items() if not k.startswith("PDF_TOOLING_")}
    done = subprocess.run(
        [sys.executable, "-m", "pdf_tooling", *argv],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "out.pdf").exists()


_ICC: Final[bytes] = b"[/ICCBased 6 0 R]"
_TINT: Final[bytes] = b"<</FunctionType 2/Domain[0 1]/N 1>>"
_LAB: Final[bytes] = b"[/Lab<</WhitePoint[1 1 1]>>]"


@pytest.mark.parametrize(
    ("megapixels", "space", "bits", "profile", "raised"),
    [
        (24, b"/DeviceRGB", 8, b"", True),
        (26, b"/DeviceRGB", 8, b"", False),
        (24, b"[/CalRGB<</WhitePoint[1 1 1]>>]", 8, b"", True),
        (24, _ICC, 8, b"/N 3", True),
        (24, _ICC, 8, b"/N 3/Alternate 7 0 R", True),
        (24, _ICC, 8, b"/N 3/Alternate/DeviceCMYK", False),
        (24, _ICC, 8, b"/N 4", False),
        (74, _ICC, 8, b"/N 1", True),
        (24, b"/DeviceCMYK", 8, b"", False),
        (24, b"[/Separation/Spot/DeviceRGB" + _TINT + b"]", 8, b"", True),
        (24, b"[/Separation/Spot/DeviceCMYK" + _TINT + b"]", 8, b"", False),
        (74, b"[/Indexed/DeviceRGB 1<ff00000000ff>]", 4, b"", True),
        (76, b"[/Indexed/DeviceRGB 1<ff00000000ff>]", 4, b"", False),
        (74, b"/DeviceGray", 1, b"", True),
        (24, b"[/Pattern null]", 8, b"", True),  # odd, but pypdf reads one sample
        # Valid: spot colours, usually given in /Lab.
        (24, b"[/Separation/Spot" + _LAB + _TINT + b"]", 8, b"", True),
        (24, b"[/DeviceN[/A/B/C]" + _LAB + _TINT + b"]", 8, b"", True),
        (26, b"[/DeviceN[/A/B/C]" + _LAB + _TINT + b"]", 8, b"", False),
        # Crafted: each looks like one sample per pixel, and pypdf reads 3 or 4.
        (26, b"[7 0 R]", 4, b"", False),
        (24, _ICC, 8, b"/N 4/Alternate 9 0 R", False),
        (24, _ICC, 8, b"/N 4/Alternate/CalGray", False),
        (24, b"[/DeviceN[/A/B/C/D]/CalGray" + _TINT + b"]", 8, b"", False),
        (24, b"/CalGray/Colors 4", 8, b"", False),
        (24, b"/Indexed/Colors 4", 8, b"", False),
        (24, b"[/DeviceGray 0]/Colors 4", 8, b"", False),
    ],
)
def test_ac8_ac9_raw_samples_are_counted_as_1_5_0_counted_them(
    megapixels: int, space: bytes, bits: int, profile: bytes, raised: bool
) -> None:
    """The size alone: nothing is decoded. The width is an indirect reference on purpose."""
    image = _picture((1000, megapixels * 1000), space, bits, _FLATE, b"").replace(
        b"/Width 1000", b"/Width 8 0 R"
    )
    data = _drawn(image, _stream(b"", profile), b"/DeviceRGB", b"1000", b"/DeviceGray")
    assert _limits(data) == [4 * 178_956_970 if raised else _LIMIT]


def test_ac8_ac9_an_image_inside_a_form_gets_its_own_limit() -> None:
    form = b"/Type/XObject/Subtype/Form/BBox[0 0 9 9]/Resources<</XObject<</A 6 0 R/B 7 0 R>>>>"
    large = _picture((6000, 4000), b"/DeviceRGB", 8, _FLATE, b"")
    assert _limits(_drawn(_stream(b"/A Do /B Do", form), large, _HOLLOW)) == [
        4 * 178_956_970,
        _LIMIT,
    ]


def _limits(data: bytes) -> list[int]:
    page = pypdf.PdfReader(io.BytesIO(data)).pages[0]
    return [pypdf_structure._image_buffer_limit(page, key) for key in page.images.keys()]  # noqa: SIM118


_PROFILES: Final[tuple[bytes, ...]] = tuple(
    count + alternate
    for count in (b"", b"/N 1", b"/N 3", b"/N 4", b"/N 7")
    for alternate in (b"", b"/Alternate/DeviceGray", b"/Alternate 6 0 R", b"/Alternate/CalGray")
)


def _colour_spaces() -> Iterator[bytes]:
    """Colour spaces, most of them not valid.

    Objects 6: /DeviceRGB, 7: /CalGray, 8 on: the profiles, and after them /Indexed.
    """
    simple = [b"/DeviceGray", b"/DeviceRGB", b"/DeviceCMYK", b"/CalGray", b"/CalRGB", b"/Indexed"]
    simple += [b"/Pattern", b"/Foo", b"null", b"5", b"<<>>", b"[]", b"[/DeviceRGB]"]
    simple += [b"[/Pattern null]", b"[/DeviceGray 0]", b"[/CalGray<<>>]", b"[/CalRGB<<>>]", _LAB]
    simple += [b"[/ICCBased]", b"[/DeviceN[/A]]", b"[/Separation/S]", b"[6 0 R]", b"[6 0 R 0]"]
    simple += [b"[7 0 R 0]", b"6 0 R", b"99 0 R"]
    simple += [b"[/ICCBased %d 0 R]" % (8 + number) for number in range(len(_PROFILES))]
    yield from simple
    # Three forms that each catch a wrong count the others miss: deep nesting, inks that are
    # not a list, and a family name behind a reference, which pypdf does not follow.
    nested = b"/DeviceCMYK"
    for _ in range(10):
        nested = b"[/Separation/Spot " + nested + _TINT + b"]"
    yield nested
    yield b"[/DeviceN(abcd)/CalGray" + _TINT + b"]"
    yield b"[%d 0 R/DeviceRGB 1<000000000000>]" % (8 + len(_PROFILES))
    for base in simple:
        yield b"[/Indexed " + base + b" 1<000000000000>]"
        yield b"[/Separation/Spot " + base + _TINT + b"]"
        for inks in (b"", b"/A", b"/A/B", b"/A/B/C", b"/A/B/C/D", b"/A/B/C/D/E"):
            several = b"[/DeviceN[" + inks + b"]" + base + _TINT + b"]"
            yield several
            yield b"[/Separation/Spot" + several + _TINT + b"]"


@pytest.mark.parametrize(
    "bits", [b"1", b"2", b"4", b"8", b"16", b"8/Colors 3", b"8/Colors 4", b"8/Colors 7"]
)
def test_ac8_ac9_samples_are_counted_as_the_installed_pypdf_counts_them(
    bits: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Too low a count opens the higher limit to a crafted file; too high refuses a valid one."""
    spaces, side = tuple(_colour_spaces()), 4
    parts = (
        b"/DeviceRGB",
        b"/CalGray",
        *(_stream(b"", profile) for profile in _PROFILES),
        b"/Indexed",
    )
    first = 6 + len(parts)
    names = b"".join(b"/Im%d %d 0 R" % (n, first + n) for n in range(len(spaces)))
    head = b"/Type/XObject/Subtype/Image/Width %d/Height %d/Filter/FlateDecode" % (side, side)
    images = (
        _stream(
            zlib.compress(bytes(side**2)), head + b"/BitsPerComponent " + bits + b"/ColorSpace " + s
        )
        for s in spaces
    )
    page = _page(b"4 0 R", b"/XObject<<" + names + b">>")
    file = _pdf(_CATALOG, _PAGES, page, _stream(b""), b"null", *parts, *images)
    resources: Any = pypdf.PdfReader(io.BytesIO(file)).pages[0]["/Resources"]
    modes: list[str] = []

    def stop(mode: str, *_: Any) -> Any:
        modes.append(mode)
        raise KeyboardInterrupt

    monkeypatch.setattr(PIL.Image, "frombytes", stop)  # pypdf turns raw data into an image here
    compared, wrong = 0, []
    for number, space in enumerate(spaces):
        image = resources["/XObject"][f"/Im{number}"]
        modes.clear()
        with contextlib.suppress(Exception, KeyboardInterrupt):
            image.decode_as_image()
        if modes and modes[0]:  # else pypdf gave up before reading the data
            compared += 1
            counted = pypdf_structure._raw_samples_per_pixel(image)
            if counted != len(modes[0]):
                wrong.append((space, modes[0], counted))
    assert not wrong
    assert compared > len(spaces) // 2
