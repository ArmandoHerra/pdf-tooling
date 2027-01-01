"""PDF-183 (R-08, ledger `9a41fb48db`, `B-477`) -- the page-rebuild verbs carry the
input's trailer ``/ID`` first element and regenerate the second (ISO 32000-2
section 14.4). An input without a usable ``/ID`` gets none (PDF-191).

The seam: ``PypdfStructureWriter`` builds a fresh ``pypdf.PdfWriter()`` whose ``_ID``
is ``None``, so ``rotate``, ``extract``, ``delete``, ``reorder``, ``merge``,
``split``, ``watermark``, ``stamp`` and ``ocr`` wrote no ``/ID``; ``compress
--images`` lost ``ID[0]`` to qpdf's fresh pair. Provenance: measured by the spec's
E2 census at ``251fcfd``, re-driven at the landing base ``df5c112``.

Every assertion reads the written file's trailer with pikepdf and compares whole
values (bytes, tuples, lists), never ``in`` (``SWEEP_1_CEILING`` stays 79). No
assertion reads host-tool wording. ``ID[1]`` is never expected to have a given value in a
qpdf-written output (qpdf re-rolls it). Nothing here depends on CPU count, file order or
locale, and only ``test_pdf191_no_identifier_repeats_between_two_seconds`` needs the clock:
it sleeps past the second in which its first round ended.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Final

import pikepdf
import pypdf
import pypdfium2
import pytest
from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    IndirectObject,
    NameObject,
    NumberObject,
)

from pdf_tooling.adapters.pypdf_structure import _file_ids_attr

TESTS_DIR = Path(__file__).resolve().parents[1]
if str(TESTS_DIR) not in sys.path:  # pragma: no cover - import plumbing
    sys.path.insert(0, str(TESTS_DIR))

from registry import discover_verbs, run_cli  # noqa: E402

# Fixed literals: `A` and `B` are fixture (i)'s two /ID elements. `B` is read back
# from the saved file (qpdf's `static_id` replaces the requested literal).
ID_A: Final[bytes] = bytes(range(0xA0, 0xB0))
ID_B_REQUESTED: Final[bytes] = bytes(range(0x10, 0x20))
ID_V: Final[bytes] = bytes(range(0x60, 0x70))
PASSWORD: Final[str] = "pw-183"
OWNER_PASSWORD: Final[str] = "ow-183"

#: leaf -> argv with `<in>`, `<two>`, `<layer>`, `<out>` and `<parts>` placeholders.
#: Its keys are exactly the 9 page leaves of the spec's E2 census.
LEAF_ARGV: Final[dict[str, tuple[str, ...]]] = {
    "rotate": ("rotate", "<in>", "--pages", "1", "--angle", "90", "-O", "<out>"),
    "extract": ("extract", "<in>", "--pages", "1,3", "-O", "<out>"),
    "delete": ("delete", "<in>", "--pages", "1", "-O", "<out>"),
    "reorder": ("reorder", "<in>", "--pages", "3,2,1", "-O", "<out>"),
    "merge": ("merge", "<in>", "<two>", "-O", "<out>"),
    "split": (
        "split",
        "<in>",
        "--each-page",
        "--out-dir",
        "<parts>",
        "--name",
        "part-{page}.{ext}",
    ),
    "watermark": ("watermark", "<in>", "--text", "DRAFT", "-O", "<out>"),
    "stamp": ("stamp", "<in>", "--from", "<layer>", "-O", "<out>"),
    "ocr": ("ocr", "<in>", "-O", "<out>"),
}

#: The 9 page leaves of the spec's E2 census, as a module-level constant: the engine-gating
#: census reads string constants in a test BODY, so spelling `ocr` inside the engine-free
#: totality arm would make it an ungated engine-blind drive.
PAGE_LEAVES: Final[frozenset[str]] = frozenset(
    ("rotate", "extract", "delete", "reorder", "merge", "split", "watermark", "stamp", "ocr")
)

#: Every other mutating verb that takes a positional operand, with why it is not a
#: pypdf page rebuild (so a new verb in neither dict reds `ac1_population` by name).
NOT_PYPDF_REBUILD: Final[dict[str, str]] = {
    "compose": "reportlab writer; mints its own pair",
    "compress": "qpdf save; ID[0] kept at base (--images: AC7)",
    "convert": "soffice writer; mints its own pair",
    "create": "reportlab writer; mints its own pair",
    "decrypt": "qpdf save; ID[0] kept at base",
    "encrypt": "qpdf save; ID[0] kept at base",
    "linearize": "qpdf save; ID[0] kept at base",
    "meta get": "read-only report; writes no PDF",
    "meta set": "clone_from writer; both elements kept",
    "permissions": "read-only report; writes no PDF",
    "rasterize": "writes images, not a PDF",
    "repair": "qpdf save; ID[0] kept at base",
    "tables": "writes CSV, not a PDF",
    "text": "writes text, not a PDF",
}

#: Engine a leaf's cells need; module-level so only the marker, not every cell, names it.
ENGINE_FOR_LEAF: Final[dict[str, str]] = {"ocr": "tesseract"}

#: encrypted variants: name -> (pikepdf.Encryption kwargs, password the cell supplies).
ENCRYPTED_VARIANTS: Final[dict[str, tuple[dict[str, Any], str]]] = {
    "rc4-r3-owner": (
        {"user": "", "owner": OWNER_PASSWORD, "R": 3, "aes": False, "metadata": False},
        OWNER_PASSWORD,
    ),
    "rc4-r3-user": (
        {"user": PASSWORD, "owner": OWNER_PASSWORD, "R": 3, "aes": False, "metadata": False},
        PASSWORD,
    ),
    "aes-r4-owner": ({"user": "", "owner": OWNER_PASSWORD, "R": 4}, OWNER_PASSWORD),
    "aes-r4-user": ({"user": PASSWORD, "owner": OWNER_PASSWORD, "R": 4}, PASSWORD),
    "aes-r6-owner": ({"user": "", "owner": OWNER_PASSWORD, "R": 6}, OWNER_PASSWORD),
    "aes-r6-user": ({"user": PASSWORD, "owner": OWNER_PASSWORD, "R": 6}, PASSWORD),
}

#: malformed trailer /ID values, written with a pypdf writer (never through qpdf).
MALFORMED_IDS: Final[dict[str, str]] = {
    "one-element": "one",
    "integers": "ints",
    "empty-array": "empty",
    "name": "name",
}


def ac1_population() -> set[str]:
    return {
        v.name
        for v in discover_verbs()
        if not v.is_group and v.is_mutating and v.takes_positional_argument
    }


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


def _xmp(creator: str) -> bytes:
    return (
        '<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?>'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF '
        'xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f"<dc:creator><rdf:Seq><rdf:li>{creator}</rdf:li></rdf:Seq></dc:creator>"
        "</rdf:Description></rdf:RDF></x:xmpmeta><?xpacket end='w'?>"
    ).encode()


def _pikepdf_base(pages: int, id0: bytes, id1: bytes, *, info: bool) -> pikepdf.Pdf:
    pdf = pikepdf.new()
    for number in range(pages):
        page = pdf.add_blank_page()
        # distinct content per page, so split parts differ in their content checksum
        page.Contents = pdf.make_stream(f"% page {number}".encode())
    pdf.trailer.ID = pikepdf.Array([pikepdf.String(id0), pikepdf.String(id1)])
    if info:
        pdf.docinfo["/Title"] = pikepdf.String("fixture title")
        pdf.Root.Metadata = pdf.make_stream(_xmp("fixture"))
        pdf.Root.Metadata.Type = pikepdf.Name.Metadata
        pdf.Root.Metadata.Subtype = pikepdf.Name.XML
    return pdf


def _pypdf_pdf(path: Path, id_value: Any, *, pages: int = 3) -> None:
    writer = pypdf.PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(612, 792)
    if id_value is not None:
        setattr(writer, _file_ids_attr(writer), id_value)  # fixtures only: a hand-set trailer /ID
    with path.open("wb") as handle:
        writer.write(handle)


def read_id(path: Path, password: str = "") -> tuple[bytes, ...] | None:
    """The output trailer /ID as a tuple of bytes, or None when absent."""
    with pikepdf.open(path, password=password) as pdf:
        if "/ID" not in pdf.trailer:
            return None
        return tuple(bytes(item) for item in pdf.trailer["/ID"])


def raw_id_kinds(path: Path) -> tuple[bool, list[str]]:
    """(is the trailer /ID indirect, the pypdf class names of its elements)."""
    reader = pypdf.PdfReader(str(path))
    raw = reader.trailer.raw_get("/ID")
    resolved = raw.get_object()
    kinds = [type(item.get_object()).__name__ for item in resolved]
    return isinstance(raw, IndirectObject), kinds


def _id_bytes(reader: pypdf.PdfReader) -> list[bytes]:
    """The trailer /ID elements of a pypdf read, as original bytes (an empty one reads as text)."""
    found: list[bytes] = []
    for item in reader.trailer["/ID"]:
        if isinstance(item, pypdf.generic.TextStringObject):
            found.append(item.original_bytes)
        else:
            found.append(bytes(item))
    return found


def build_image_pdf(path: Path) -> None:
    pdf = _pikepdf_base(1, ID_A, ID_B_REQUESTED, info=False)
    width = height = 240
    data = bytes(
        (x * 7 + y * 3 + c * 50) % 256
        for y in range(height)
        for x in range(width)
        for c in range(3)
    )
    image = pdf.make_stream(data)
    image.Type = pikepdf.Name.XObject
    image.Subtype = pikepdf.Name.Image
    image.Width = width
    image.Height = height
    image.ColorSpace = pikepdf.Name.DeviceRGB
    image.BitsPerComponent = 8
    page = pdf.pages[0]
    page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=image))
    page.Contents = pdf.make_stream(b"q 300 0 0 300 50 50 cm /Im0 Do Q")
    pdf.save(path, static_id=True)


@pytest.fixture(scope="module")
def fx(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    directory = tmp_path_factory.mktemp("pdf183-fixtures")
    out: dict[str, Path] = {}

    def at(name: str) -> Path:
        out[name] = directory / f"{name}.pdf"
        return out[name]

    _pikepdf_base(3, ID_A, ID_B_REQUESTED, info=True).save(at("direct"), static_id=True)
    _pikepdf_base(2, ID_V, ID_V[::-1], info=True).save(at("second"), static_id=True)
    _pikepdf_base(1, ID_V, ID_V[::-1], info=False).save(at("layer"), static_id=True)
    _pypdf_pdf(at("noid"), None)
    # (iii) an indirect /ID array: built with a pypdf writer, read back as indirect
    writer = pypdf.PdfWriter()
    for _ in range(3):
        writer.add_blank_page(612, 792)
    id_ref = writer._add_object(  # noqa: SLF001 -- fixtures only
        ArrayObject([ByteStringObject(ID_A), ByteStringObject(ID_B_REQUESTED)])
    )
    setattr(writer, _file_ids_attr(writer), id_ref)
    with at("indirect").open("wb") as handle:
        writer.write(handle)
    indirect, kinds = raw_id_kinds(out["indirect"])
    assert indirect is True, "fixture (iii) must carry an indirect /ID"
    assert kinds == ["ByteStringObject", "ByteStringObject"]
    for variant, (kwargs, _password) in ENCRYPTED_VARIANTS.items():
        _pikepdf_base(3, ID_A, ID_B_REQUESTED, info=True).save(
            at(f"enc-{variant}"), static_id=True, encryption=pikepdf.Encryption(**kwargs)
        )
    # malformed /ID values: pypdf writers, asserted on read-back before any cell uses them
    _pypdf_pdf(at("bad-one-element"), ArrayObject([ByteStringObject(ID_A)]))
    _pypdf_pdf(at("bad-integers"), ArrayObject([NumberObject(1), NumberObject(2)]))
    _pypdf_pdf(at("bad-empty-array"), ArrayObject([]))
    _pypdf_pdf(at("bad-name"), NameObject("/NotAnArray"))
    _pypdf_pdf(at("bad-empty-id0"), ArrayObject([ByteStringObject(b""), ByteStringObject(b"\x06")]))
    reader = pypdf.PdfReader(str(out["bad-one-element"]))
    assert [bytes(item) for item in reader.trailer["/ID"]] == [ID_A]
    reader = pypdf.PdfReader(str(out["bad-integers"]))
    assert [int(item) for item in reader.trailer["/ID"]] == [1, 2]
    reader = pypdf.PdfReader(str(out["bad-empty-array"]))
    assert list(reader.trailer["/ID"]) == []
    reader = pypdf.PdfReader(str(out["bad-empty-id0"]))
    assert _id_bytes(reader) == [b"", b"\x06"]
    reader = pypdf.PdfReader(str(out["bad-name"]))
    assert str(reader.trailer["/ID"]) == "/NotAnArray"
    # a short [<aa> <bb>] pair and a TextStringObject-reading ID[0] (bytes c0..cf)
    _pypdf_pdf(at("short"), ArrayObject([ByteStringObject(b"\xaa"), ByteStringObject(b"\xbb")]))
    _pypdf_pdf(
        at("textlike"),
        ArrayObject([ByteStringObject(bytes(range(0xC0, 0xD0))), ByteStringObject(ID_B_REQUESTED)]),
    )
    build_image_pdf(at("image"))
    return out


@pytest.fixture(scope="module")
def id_b(fx: dict[str, Path]) -> bytes:
    """`B`: the /ID[1] that saved fixture (i) actually holds."""
    ident = read_id(fx["direct"])
    assert ident is not None
    assert ident[0] == ID_A
    return ident[1]


class Cell:
    """One fresh directory per run: inputs copied in, a fresh output name."""

    def __init__(self, directory: Path) -> None:
        self.dir = directory

    def stage(self, name: str, source: Path) -> str:
        shutil.copy(source, self.dir / name)
        return name

    def argv(self, leaf: str) -> list[str]:
        subst = {
            "<in>": "in.pdf",
            "<two>": "two.pdf",
            "<layer>": "layer.pdf",
            "<out>": "out.pdf",
            "<parts>": "parts",
        }
        return [subst.get(token, token) for token in LEAF_ARGV[leaf]]

    def run(self, *argv: str) -> Any:
        return run_cli(*argv, "-o", "json", stdin=None, cwd=self.dir)

    def outputs(self, leaf: str) -> list[Path]:
        if leaf == "split":
            return sorted((self.dir / "parts").iterdir())
        return [self.dir / "out.pdf"]


@pytest.fixture
def cell_factory(tmp_path: Path, fx: dict[str, Path]):  # type: ignore[no-untyped-def]
    counter = {"n": 0}

    def make(source: str, *, second: str = "second", password: str | None = None) -> Cell:
        counter["n"] += 1
        directory = tmp_path / f"cell{counter['n']}"
        directory.mkdir()
        cell = Cell(directory)
        cell.stage("in.pdf", fx[source])
        cell.stage("two.pdf", fx[second])
        cell.stage("layer.pdf", fx["layer"])
        if password is not None:
            pw = directory / "pw"
            pw.write_text(password)
            pw.chmod(0o600)
        return cell

    return make


def _leaf_params() -> list[Any]:
    return [
        pytest.param(
            leaf,
            marks=pytest.mark.requires(ENGINE_FOR_LEAF[leaf]) if leaf in ENGINE_FOR_LEAF else (),
            id=leaf,
        )
        for leaf in LEAF_ARGV
    ]


def _check_valid(path: Path) -> None:
    """AC10: opens in pikepdf, a 2-element /ID of non-empty strings, no syntax findings."""
    with pikepdf.open(path) as pdf:
        ident = list(pdf.trailer["/ID"])
        assert len(ident) == 2
        for element in ident:
            assert isinstance(element, pikepdf.String)
            assert len(bytes(element)) >= 1
        assert pdf.check_pdf_syntax() == []


def _check_valid_without_id(path: Path) -> None:
    """PDF-191: no /ID, no syntax findings, and pdfium opens every page."""
    assert read_id(path) is None
    with pikepdf.open(path) as pdf:
        assert pdf.check_pdf_syntax() == []
        count = len(pdf.pages)
    document = pypdfium2.PdfDocument(path)
    try:
        assert [document[index].get_size()[0] > 0 for index in range(len(document))] == (
            [True] * count
        )
    finally:
        document.close()


def _encrypted_flags(password: str) -> list[str]:
    return ["--allow-decrypted-output", "--password-file", "pw"]


def _run_leaf(cell: Cell, leaf: str, *, flags: list[str] | None = None) -> Any:
    return cell.run(*cell.argv(leaf), *(flags or []))


# --------------------------------------------------------------------------- #
# AC1 -- population (totality) and carriage
# --------------------------------------------------------------------------- #


def test_ac1_population_is_total() -> None:
    population = ac1_population()
    assert (set(LEAF_ARGV) | set(NOT_PYPDF_REBUILD)) == population, sorted(
        (set(LEAF_ARGV) | set(NOT_PYPDF_REBUILD)) ^ population
    )
    assert set(LEAF_ARGV) & set(NOT_PYPDF_REBUILD) == set()
    assert all(isinstance(reason, str) and reason for reason in NOT_PYPDF_REBUILD.values())
    assert set(LEAF_ARGV) == PAGE_LEAVES


@pytest.mark.parametrize("leaf", _leaf_params())
@pytest.mark.parametrize("source", ["direct", "indirect"])
def test_ac1_plain_input_carries_id_zero_and_regenerates_id_one(
    cell_factory: Any, id_b: bytes, leaf: str, source: str
) -> None:
    cell = cell_factory(source)
    result = _run_leaf(cell, leaf)
    assert result.returncode == 0, result.stderr
    for output in cell.outputs(leaf):
        ident = read_id(output)
        assert ident is not None
        assert len(ident) == 2
        assert ident[0] == ID_A
        assert ident[1] != id_b
        assert ident[1] != ident[0]
        _check_valid(output)
        assert raw_id_kinds(output)[0] is False


@pytest.mark.parametrize("leaf", _leaf_params())
@pytest.mark.parametrize("variant", list(ENCRYPTED_VARIANTS))
def test_ac1_encrypted_input_carries_id_zero_and_regenerates_id_one(
    cell_factory: Any, id_b: bytes, leaf: str, variant: str
) -> None:
    password = ENCRYPTED_VARIANTS[variant][1]
    cell = cell_factory(f"enc-{variant}", password=password)
    result = _run_leaf(cell, leaf, flags=_encrypted_flags(password))
    assert result.returncode == 0, result.stderr
    for output in cell.outputs(leaf):
        ident = read_id(output)
        assert ident is not None
        assert ident[0] == ID_A
        assert ident[1] != id_b
        assert ident[1] != ident[0]
        _check_valid(output)


# --------------------------------------------------------------------------- #
# AC2 -- an input without /ID gets none (PDF-191; PDF-183 minted a pair here)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("leaf", _leaf_params())
def test_ac2_input_without_id_gets_no_id(cell_factory: Any, leaf: str) -> None:
    cell = cell_factory("noid")
    result = _run_leaf(cell, leaf)
    assert result.returncode == 0, result.stderr
    for output in cell.outputs(leaf):
        _check_valid_without_id(output)


# --------------------------------------------------------------------------- #
# AC3 -- the merge rule: the first input donates /ID[0]
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("first", "second", "carried"),
    [("direct", "second", True), ("direct", "noid", True), ("noid", "direct", False)],
    ids=["i+v", "i+ii", "ii+i"],
)
def test_ac3_merge_first_input_donates_the_identifier(
    cell_factory: Any, first: str, second: str, carried: bool
) -> None:
    cell = cell_factory(first, second=second)
    result = _run_leaf(cell, "merge")
    assert result.returncode == 0, result.stderr
    ident = read_id(cell.dir / "out.pdf")
    if carried:
        assert ident is not None
        assert ident[0] == ID_A
        assert ident[1] != ident[0]
    else:
        assert ident is None


# --------------------------------------------------------------------------- #
# AC4 -- split parts
# --------------------------------------------------------------------------- #


def test_ac4_split_parts_share_id_zero_and_differ_in_id_one(cell_factory: Any, id_b: bytes) -> None:
    cell = cell_factory("direct")
    result = _run_leaf(cell, "split")
    assert result.returncode == 0, result.stderr
    parts = cell.outputs("split")
    assert len(parts) == 3
    second_elements = []
    for part in parts:
        ident = read_id(part)
        assert ident is not None
        assert ident[0] == ID_A
        assert ident[1] != id_b
        second_elements.append(ident[1])
    assert len(set(second_elements)) == len(second_elements)


# --------------------------------------------------------------------------- #
# AC5 -- determinism
# --------------------------------------------------------------------------- #


def _digests(cell: Cell, leaf: str) -> list[str]:
    return [hashlib.sha256(path.read_bytes()).hexdigest() for path in cell.outputs(leaf)]


@pytest.mark.parametrize("leaf", _leaf_params())
def test_ac5_two_runs_are_byte_identical(cell_factory: Any, leaf: str) -> None:
    first = cell_factory("direct")
    second = cell_factory("direct")
    assert _run_leaf(first, leaf).returncode == 0
    assert _run_leaf(second, leaf).returncode == 0
    assert _digests(first, leaf) == _digests(second, leaf)


# --------------------------------------------------------------------------- #
# AC6 -- no orphan from an indirect /ID
# --------------------------------------------------------------------------- #


def unreferenced_objects(path: Path) -> int:
    """In-use objects the xref lists that no walk from the trailer reaches."""
    reader = pypdf.PdfReader(str(path))
    listed: set[tuple[int, int]] = set()
    for generation, numbers in reader.xref.items():
        listed.update((number, generation) for number in numbers)
    seen: set[tuple[int, int]] = set()
    stack: list[Any] = [reader.trailer]
    while stack:
        node = stack.pop()
        if isinstance(node, IndirectObject):
            key = (node.idnum, node.generation)
            if key in seen:
                continue
            seen.add(key)
            node = node.get_object()
        if isinstance(node, dict):
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return len(listed - seen)


@pytest.mark.parametrize("leaf", _leaf_params())
def test_ac6_indirect_id_input_leaves_no_orphan(cell_factory: Any, leaf: str) -> None:
    cell = cell_factory("indirect")
    result = _run_leaf(cell, leaf)
    assert result.returncode == 0, result.stderr
    for output in cell.outputs(leaf):
        assert raw_id_kinds(output)[0] is False
        assert unreferenced_objects(output) == 0


# --------------------------------------------------------------------------- #
# AC7 -- compress --images keeps ID[0]
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("mode", ["downsample", "recompress"])
def test_ac7_image_pass_keeps_the_first_identifier(cell_factory: Any, mode: str) -> None:
    cell = cell_factory("image")
    result = cell.run("compress", "in.pdf", "-O", "out.pdf", "--images", mode, "--image-dpi", "20")
    assert result.returncode == 0, result.stderr
    envelope = json.loads(result.stdout)
    assert envelope["items"][0]["ok"] is True
    ident = read_id(cell.dir / "out.pdf")
    assert ident is not None
    assert ident[0] == ID_A


# --------------------------------------------------------------------------- #
# AC8 -- untouched paths stay untouched
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("extra", [["--title", "X"], ["--clear-all"]], ids=["title", "clear-all"])
def test_ac8_meta_set_keeps_both_elements(cell_factory: Any, id_b: bytes, extra: list[str]) -> None:
    cell = cell_factory("direct")
    result = cell.run("meta", "set", "in.pdf", *extra, "-O", "out.pdf")
    assert result.returncode == 0, result.stderr
    assert read_id(cell.dir / "out.pdf") == (ID_A, id_b)


@pytest.mark.parametrize("verb", ["compress", "repair", "linearize"])
def test_ac8_qpdf_verbs_keep_id_zero(cell_factory: Any, verb: str) -> None:
    cell = cell_factory("direct")
    result = cell.run(verb, "in.pdf", "-O", "out.pdf")
    assert result.returncode == 0, result.stderr
    ident = read_id(cell.dir / "out.pdf")
    assert ident is not None
    assert ident[0] == ID_A


def test_ac8_encrypt_then_decrypt_keep_id_zero(cell_factory: Any) -> None:
    cell = cell_factory("direct", password=PASSWORD)
    encrypted = cell.run(
        "encrypt", "in.pdf", "--user-password-file", "pw", "--owner-password-file", "pw",
        "-O", "enc.pdf",
    )  # fmt: skip
    assert encrypted.returncode == 0, encrypted.stderr
    first = read_id(cell.dir / "enc.pdf", PASSWORD)
    assert first is not None
    assert first[0] == ID_A
    decrypted = cell.run("decrypt", "enc.pdf", "--password-file", "pw", "-O", "out.pdf")
    assert decrypted.returncode == 0, decrypted.stderr
    second = read_id(cell.dir / "out.pdf")
    assert second is not None
    assert second[0] == ID_A


def test_ac8_layer_buffer_gets_no_id(fx: dict[str, Path]) -> None:
    from pdf_tooling.ports.structure import require_structure

    engine = require_structure()
    writer = engine.new_writer(carry_metadata=False)
    with engine.open_document(fx["direct"]) as document:
        writer.append_pages(document, [1])
    buffer = io.BytesIO()
    writer.write(buffer)
    with pikepdf.open(io.BytesIO(buffer.getvalue())) as pdf:
        assert ("/ID" in pdf.trailer) is False


# --------------------------------------------------------------------------- #
# AC9 -- malformed and edge /ID values
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", ["one-element", "integers", "empty-array", "name", "empty-id0"])
def test_ac9_malformed_id_is_left_out(cell_factory: Any, fx: dict[str, Path], name: str) -> None:
    cell = cell_factory("direct")
    cell.stage("in.pdf", fx[f"bad-{name}"])
    result = _run_leaf(cell, "extract")
    assert result.returncode == 0, result.stderr
    _check_valid_without_id(cell.dir / "out.pdf")


def test_ac9_short_id_zero_is_carried(cell_factory: Any, fx: dict[str, Path]) -> None:
    cell = cell_factory("direct")
    cell.stage("in.pdf", fx["short"])
    assert _run_leaf(cell, "extract").returncode == 0
    ident = read_id(cell.dir / "out.pdf")
    assert ident is not None
    assert ident[0] == b"\xaa"
    _check_valid(cell.dir / "out.pdf")


def test_ac9_text_string_id_zero_is_carried_byte_exact(
    cell_factory: Any, fx: dict[str, Path]
) -> None:
    cell = cell_factory("direct")
    cell.stage("in.pdf", fx["textlike"])
    assert _run_leaf(cell, "extract").returncode == 0
    ident = read_id(cell.dir / "out.pdf")
    assert ident is not None
    assert ident[0] == bytes(range(0xC0, 0xD0))
    _check_valid(cell.dir / "out.pdf")


@pytest.mark.parametrize(
    "id_zero",
    [
        b"\x00A" + b"z" * 14,  # pypdf guesses UTF-16BE without a byte-order mark
        b"A\x00" + b"z" * 14,  # UTF-16LE without a byte-order mark
        b"\xfe\xff\x00A" + b"\x00z" * 6,
        b"\xff\xfeA\x00" + b"z\x00" * 6,
        b"\xef\xbb\xbf" + b"z" * 13,
    ],
    ids=["nul-first", "nul-second", "utf16be-bom", "utf16le-bom", "utf8-bom"],
)
def test_ac9_unicode_looking_id_zero_is_carried_byte_exact(
    cell_factory: Any, tmp_path: Path, id_zero: bytes
) -> None:
    """A binary ID[0] that pypdf decodes as Unicode text keeps its exact bytes:
    no byte-order mark is added and none is dropped."""
    source = tmp_path / "unicode-looking.pdf"
    _pypdf_pdf(source, ArrayObject([ByteStringObject(id_zero), ByteStringObject(ID_B_REQUESTED)]))
    read_back = pypdf.PdfReader(str(source)).trailer["/ID"][0]
    assert isinstance(read_back, pypdf.generic.TextStringObject), "the fixture must read as text"
    cell = cell_factory("direct")
    cell.stage("in.pdf", source)
    assert _run_leaf(cell, "extract").returncode == 0
    ident = read_id(cell.dir / "out.pdf")
    assert ident is not None
    assert ident[0] == id_zero
    _check_valid(cell.dir / "out.pdf")


# --------------------------------------------------------------------------- #
# AC10 -- output validity (every plain, split and malformed cell above runs
# `_check_valid`); the dedicated arm drives each leaf once over fixture (i).
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("leaf", _leaf_params())
def test_ac10_every_output_has_a_two_string_id_and_valid_syntax(
    cell_factory: Any, leaf: str
) -> None:
    cell = cell_factory("direct")
    assert _run_leaf(cell, leaf).returncode == 0
    for output in cell.outputs(leaf):
        _check_valid(output)


# --------------------------------------------------------------------------- #
# AC11 -- encrypted inputs stay unencrypted outputs, with the one honest warning
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("leaf", _leaf_params())
@pytest.mark.parametrize("variant", list(ENCRYPTED_VARIANTS))
def test_ac11_encrypted_input_writes_unencrypted_output(
    cell_factory: Any, leaf: str, variant: str
) -> None:
    password = ENCRYPTED_VARIANTS[variant][1]
    cell = cell_factory(f"enc-{variant}", password=password)
    result = _run_leaf(cell, leaf, flags=_encrypted_flags(password))
    assert result.returncode == 0, result.stderr
    for output in cell.outputs(leaf):
        assert pypdf.PdfReader(str(output)).is_encrypted is False
    argv = cell.argv(leaf)
    operand = argv[1]
    expected = [f"{operand}: input is encrypted; {leaf} writes its output unencrypted"]
    # PDF-196: what else is dropped cannot be looked up without the user password.
    if variant.endswith("-user"):
        parts = "form, tags, document language" if leaf == "merge" else "bookmarks, form, tags"
        expected.append(
            f"{operand}: {leaf} does not carry an input's attached files, {parts} and other "
            "document-level content to its output; this input needs a password to read, so "
            "whether it has any was not checked"
        )
    if leaf == "merge":
        second = argv[2]
        expected.append(
            f"{second}: merge does not carry the input's document /Info and XMP metadata "
            "packet to its output"
        )
    assert json.loads(result.stdout)["warnings"] == expected


# --------------------------------------------------------------------------- #
# PDF-191 -- an input without /ID gets no identifier that repeats
# --------------------------------------------------------------------------- #

#: qpdf writes these outputs and adds an /ID when it finds none
_QPDF_WRITTEN: Final[dict[str, tuple[str, ...]]] = {
    "compress": ("compress", "in.pdf"),
    "downsample": ("compress", "in.pdf", "--images", "downsample", "--image-dpi", "20"),
    "recompress": ("compress", "in.pdf", "--images", "recompress"),
    "repair": ("repair", "in.pdf"),
    "linearize": ("linearize", "in.pdf"),
}


def _encrypted_by_four(cell: Cell, plain: Path) -> dict[str, tuple[bytes, ...] | None]:
    """The /ID, readable without a password, after each way to encrypt ``plain``."""
    keys = ("--user-password-file", "pw", "--owner-password-file", "pw")
    for name, extra in (("encrypt", ()), ("encrypt --legacy", ("--legacy",))):
        result = cell.run("encrypt", str(plain), *extra, *keys, "-O", f"{name}.pdf")
        assert result.returncode == 0, result.stderr
    with pikepdf.open(plain) as pdf:
        pdf.save(
            cell.dir / "pikepdf.pdf",
            encryption=pikepdf.Encryption(user=PASSWORD, owner=PASSWORD, R=6),
        )
    writer = pypdf.PdfWriter(clone_from=str(plain))
    writer.encrypt(PASSWORD, PASSWORD, algorithm="RC4-128")
    writer.write(cell.dir / "pypdf.pdf")
    names = ("encrypt", "encrypt --legacy", "pikepdf", "pypdf")
    return {name: read_id(cell.dir / f"{name}.pdf", PASSWORD) for name in names}


def test_pdf191_no_identifier_repeats_between_two_seconds(
    cell_factory: Any, fx: dict[str, Path]
) -> None:
    """An identifier that the same document gives again could confirm a guess about it."""
    writer = pypdf.PdfWriter()
    writer.append(pypdf.PdfReader(str(fx["image"])))  # `append` leaves its /ID behind
    rounds: list[dict[str, tuple[bytes, ...] | None]] = []
    extracted: list[bytes] = []
    for number in range(2):
        if number:
            time.sleep(1.1)  # the two rounds must not share a second
        cell = cell_factory("noid", password=PASSWORD)
        writer.write(cell.dir / "in.pdf")
        assert read_id(cell.dir / "in.pdf") is None
        for name, argv in _QPDF_WRITTEN.items():
            result = cell.run(*argv, "-O", f"{name}.pdf")
            assert result.returncode == 0, result.stderr
        found = {name: read_id(cell.dir / f"{name}.pdf") for name in _QPDF_WRITTEN}
        result = cell.run("extract", "in.pdf", "--pages", "1", "-O", "out.pdf")
        assert result.returncode == 0, result.stderr
        extracted.append((cell.dir / "out.pdf").read_bytes())
        rounds.append({**found, **_encrypted_by_four(cell, cell.dir / "out.pdf")})
    assert [{len(ident or ()) for ident in found.values()} for found in rounds] == [{2}, {2}]
    first, second = rounds
    assert {name for name in first if set(first[name] or ()) & set(second[name] or ())} == set()
    assert extracted[0] == extracted[1], "the same input must give the same bytes"


def test_pdf191_meta_set_adds_no_id(cell_factory: Any) -> None:
    cell = cell_factory("noid")
    result = cell.run("meta", "set", "in.pdf", "--title", "T", "-O", "out.pdf")
    assert result.returncode == 0, result.stderr
    assert read_id(cell.dir / "out.pdf") is None
