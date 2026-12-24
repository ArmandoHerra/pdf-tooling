"""PDF-186 -- the pypdf 7 migration, on both pypdf majors.

No engine binary and no tesseract: the OCR layer transform is driven with a
synthetic reportlab layer. Every node holds on the locked pypdf 7.2.0 and, as
measured for this spec, on 6.21.4. No node matches pypdf's message wording.
"""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import types
import warnings
from pathlib import Path
from typing import Any, Final

import pikepdf
import pypdf
import pytest
from pypdf.generic import ArrayObject, ByteStringObject, ContentStream
from reportlab.pdfgen import canvas

TESTS_DIR = Path(__file__).resolve().parents[1]
if str(TESTS_DIR) not in sys.path:  # pragma: no cover - import plumbing
    sys.path.insert(0, str(TESTS_DIR))

import corpus  # noqa: E402
from pdf_tooling.adapters import pypdf_structure  # noqa: E402
from pdf_tooling.adapters.tesseract_ocr import _normalize_layer_geometry  # noqa: E402

PAGE: Final[tuple[float, float]] = (612.0, 792.0)

#: ``(layer size, rotation) -> the first `cm` operands``, measured on base code
#: with pypdf 6.21.4.
CM: Final[dict[tuple[tuple[int, int], int], tuple[float, ...]]] = {
    ((612, 792), 0): (1, 0, 0, 1, 0, 0),
    ((612, 792), 90): (0, 1.29411765, -0.77272727, 0, 612, 0),
    ((612, 792), 180): (-1, 0, 0, -1, 612, 792),
    ((612, 792), 270): (0, -1.29411765, 0.77272727, 0, 0, 792),
    ((600, 780), 0): (1.02, 0, 0, 1.01538462, 0, 0),
    ((600, 780), 90): (0, 1.32, -0.78461538, 0, 612, 0),
    ((600, 780), 180): (-1.02, 0, 0, -1.01538462, 612, 792),
    ((600, 780), 270): (0, -1.32, 0.78461538, 0, 0, 792),
    ((792, 612), 0): (0.77272727, 0, 0, 1.29411765, 0, 0),
    ((792, 612), 90): (0, 1, -1, 0, 612, 0),
    ((792, 612), 180): (-0.77272727, 0, 0, -1.29411765, 612, 792),
    ((792, 612), 270): (0, -1, 1, 0, 0, 792),
}
CELLS: Final = [
    pytest.param(size, rotation, id=f"{size[0]}x{size[1]}-r{rotation}") for size, rotation in CM
]

XMP_FIXTURE_SHA: Final[str] = "1206cf155ea91037a5ae7174531dc13a87af3bdabf0bbb3a5bd1f4107b49dd13"
REWRITTEN_METADATA_SHA: Final[str] = (
    "cbdbd6c1d6c7a11bcb9d8c3cd2d5a14e2b88f4f4fa171fce484572f38702ada6"
)
REWRITTEN_OUTPUT_SHA: Final[str] = (
    "8b27b71a0ea0c8ceb28e3c78c12e24f68c6a84672b471fdc5b22a299808439e4"
)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _need(name: str) -> Any:
    """A name this spec adds: absent, it fails by assertion, not at import."""
    found = getattr(pypdf_structure, name, None)
    assert found is not None, f"pypdf_structure.{name} does not exist"
    return found


def _layer(size: tuple[int, int]) -> bytes:
    buffer = io.BytesIO()
    made = canvas.Canvas(buffer, pagesize=size)
    made.drawString(72, 100, "layer")
    made.showPage()
    made.save()
    return buffer.getvalue()


def _normalize(size: tuple[int, int], rotation: int) -> bytes:
    return _normalize_layer_geometry(
        _layer(size), page_width_pt=PAGE[0], page_height_pt=PAGE[1], rotation=rotation
    )


@pytest.mark.parametrize(("size", "rotation"), CELLS)
def test_ac1_ocr_layer_is_writer_attached_before_its_transform(
    size: tuple[int, int], rotation: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = pypdf.PageObject.add_transformation
    attached: list[bool] = []

    def spy(self: Any, *args: Any, **kwargs: Any) -> Any:
        attached.append(isinstance(self.indirect_reference.pdf, pypdf.PdfWriter))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(pypdf.PageObject, "add_transformation", spy)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        _normalize(size, rotation)

    assert attached and all(attached), f"add_transformation on a reader page: {attached}"
    package = Path(pypdf.__file__).resolve().parent
    from_pypdf = [
        entry
        for entry in caught
        if issubclass(entry.category, DeprecationWarning)
        and Path(entry.filename).resolve().is_relative_to(package)
    ]
    assert len(from_pypdf) == 0, [str(entry.message) for entry in from_pypdf]


@pytest.mark.parametrize(("size", "rotation"), CELLS)
def test_ac2_ocr_layer_geometry_is_unchanged(size: tuple[int, int], rotation: int) -> None:
    # Warnings are recorded and ignored here: AC1 owns them, and the literals
    # alone decide this node under `-W error`.
    with warnings.catch_warnings(record=True):
        warnings.simplefilter("always")
        output = _normalize(size, rotation)

    reader = pypdf.PdfReader(io.BytesIO(output))
    page = reader.pages[0]
    operations = ContentStream(page.get_contents(), reader).operations
    first_cm = next(operands for operands, operator in operations if operator == b"cm")
    assert [float(value) for value in first_cm] == pytest.approx(
        CM[size, rotation], abs=1e-6, rel=0
    )
    for box in (page.mediabox, page.cropbox):
        assert [float(value) for value in box] == [0, 0, *PAGE]


def test_ac4_outline_items_are_passed_by_keyword(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = tmp_path / "plain.pdf"
    plain.write_bytes(_layer((612, 792)))
    outlined = tmp_path / "outlined.pdf"
    builder = pypdf.PdfWriter()
    builder.append(pypdf.PdfReader(str(plain)))
    builder.add_outline_item(title="first", page_number=0)
    with outlined.open("wb") as handle:
        builder.write(handle)

    original = pypdf.PdfWriter.add_outline_item
    positional: list[int] = []

    def spy(self: Any, *args: Any, **kwargs: Any) -> Any:
        positional.append(len(args))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(pypdf.PdfWriter, "add_outline_item", spy)
    adapter = pypdf_structure.PypdfStructureAdapter()
    with adapter.open_document(outlined) as document:
        writer = adapter.new_writer()
        writer.append_pages(document, [1])
        with warnings.catch_warnings(record=True):
            warnings.simplefilter("always")
            writer.add_outline_entry("entry", 1)
            added = len(positional)
            writer.import_outline(document, page_map={1: 1})

    assert added >= 1 and len(positional) > added, "both sites must reach add_outline_item"
    assert positional == [0] * len(positional), f"positional arguments passed: {positional}"


def test_ac5_file_ids_attr_resolves_either_name_and_fails_closed() -> None:
    resolve = _need("_file_ids_attr")
    assert resolve(types.SimpleNamespace(_ID=None)) == "_ID"
    assert resolve(types.SimpleNamespace(_file_identifiers=None)) == "_file_identifiers"
    both = types.SimpleNamespace(_ID=None, _file_identifiers=None)
    assert resolve(both) == "_file_identifiers"
    with pytest.raises(AttributeError):
        resolve(types.SimpleNamespace())

    writer = pypdf.PdfWriter()
    writer.add_blank_page(612, 792)
    element = ByteStringObject(b"0123456789abcdef")
    reference = writer._add_object(ArrayObject([element, element]))  # noqa: SLF001
    setattr(writer, resolve(writer), reference)
    pypdf_structure._drop_unreachable(writer)  # noqa: SLF001
    assert writer._objects[reference.idnum - 1] is not None, "the /ID array was dropped"  # noqa: SLF001


def test_ac7_xmp_bearing_fixture_is_version_stable(tmp_path: Path) -> None:
    path, _ = corpus._build_xmp_bearing(tmp_path)  # noqa: SLF001
    data = path.read_bytes()
    assert (_sha(data), len(data)) == (XMP_FIXTURE_SHA, 2050)
    with pikepdf.open(path) as pdf:
        packet = pdf.Root.Metadata.read_bytes()
    assert packet.startswith(b'<?xml version="1.0" encoding="utf-8"?>')


def test_ac7_meta_set_rewrite_output_is_frozen(tmp_path: Path) -> None:
    source_root = TESTS_DIR.parent / "src"
    probe = subprocess.run(
        [sys.executable, "-c", "import pdf_tooling; print(pdf_tooling.__file__)"],
        capture_output=True,
        text=True,
        check=True,
        cwd=tmp_path,
    )
    assert Path(probe.stdout.strip()).is_relative_to(source_root), probe.stdout

    path, _ = corpus._build_xmp_bearing(tmp_path)  # noqa: SLF001
    out = tmp_path / "out.pdf"
    argv = ["meta", "set", str(path), "--title", "X", "-O", str(out), "-o", "json"]
    run = subprocess.run(
        [sys.executable, "-m", "pdf_tooling", *argv],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
    )
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout)["exit_code"] == 0
    # The packet first: a serializer break reds on the packet itself.
    with pikepdf.open(out) as pdf:
        packet = pdf.Root.Metadata.read_bytes()
    assert (_sha(packet), len(packet)) == (REWRITTEN_METADATA_SHA, 667)
    data = out.read_bytes()
    assert (_sha(data), len(data)) == (REWRITTEN_OUTPUT_SHA, 2018)
