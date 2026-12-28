"""PDF-193: `stamp` draws the notes of the stamp page right and changes only the chosen pages."""

from __future__ import annotations

import io
import json
import re
import subprocess
import threading
from collections.abc import Callable, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

import pikepdf
import pypdfium2 as pdfium  # type: ignore[import-untyped]
import pytest
from PIL import Image, ImageChops
from test_pdf190_typed_pypdf_read_errors import Shell, shell  # noqa: F401  (a fixture)

from pdf_tooling.adapters import pypdf_structure
from pdf_tooling.adapters.pypdf_structure import PypdfStructureAdapter
from pdf_tooling.errors import FailureError

_Run = Callable[..., tuple[int, str, bytes]]
#: A command has to end. Each one here takes well under this.
_SECONDS: Final = 30


def _ended(shell: Shell, arguments: list[str], folder: Path) -> tuple[int, str]:  # noqa: F811
    """The exit code and the JSON of a command, which has to end within ``_SECONDS``.

    A command that is late, or interrupted, takes the child process with it, and the next command
    starts a new one. No timer is left running.
    """
    late = threading.Event()
    killed: list[subprocess.Popen[str]] = []

    def kill() -> None:
        child = shell._child
        if child is not None:
            killed.append(child)
            child.kill()

    def stop() -> None:
        late.set()
        kill()

    timer = threading.Timer(_SECONDS, stop)
    timer.start()
    done = None
    try:
        done = shell([*arguments, "-o", "json"], folder)
    except (AssertionError, OSError):
        if not late.is_set():
            raise
    finally:
        timer.cancel()
        timer.join()
        if done is None and not late.is_set():
            kill()
        for child in killed:
            child.communicate()  # waits for it, and closes its pipes
            shell._child = None
    if done is None or late.is_set():
        pytest.fail(f"`{arguments[0]}` did not end within {_SECONDS} seconds")
    assert "Traceback" not in done.stderr, done.stderr
    return done.returncode, done.stdout


@pytest.fixture
def run(shell: Shell, tmp_path: Path) -> _Run:  # noqa: F811
    """One command on `in.pdf`: the exit code, the error and the output."""

    def call(source: bytes, layer: bytes | None, *arguments: str) -> tuple[int, str, bytes]:
        (tmp_path / "in.pdf").write_bytes(source)
        verb = ["watermark", "in.pdf", "--text", "Mark"]
        if layer is not None:
            (tmp_path / "from.pdf").write_bytes(layer)
            verb = ["stamp", "in.pdf", "--from", "from.pdf"]
        code, answer = _ended(shell, [*verb, "-O", "out.pdf", *arguments], tmp_path)
        out = tmp_path / "out.pdf"
        written = out.read_bytes() if out.exists() else b""
        payload: dict[str, Any] = json.loads(answer)
        found = payload.get("error") or (payload.get("items") or [{}])[0].get("error") or {}
        return code, str(found.get("message", "")), written

    return call


def _pdf(objects: Mapping[int, bytes], entries: Mapping[int, bytes] = {}) -> bytes:  # noqa: B006
    """A file with a table. *entries* replaces lines of the table."""
    data, lines = b"%PDF-1.7\n", {0: b"0000000000 65535 f \n"}
    for number, body in objects.items():
        lines[number] = b"%010d 00000 n \n" % len(data)
        data += (b"" if body[:1].isdigit() else b"%d 0 obj\n" % number) + body + b"\nendobj\n"
    size, start = max(lines) + 1, len(data)
    table = b"".join(lines.get(n, b"0000000000 00000 f \n") for n in range(size))
    for number, line in entries.items():
        table = table[: 20 * number] + line + table[20 * number + 20 :]
    data += b"xref\n0 %d\n" % size + table + b"trailer<</Size %d/Root 1 0 R>>\n" % size
    return data + b"startxref\n%d\n%%%%EOF\n" % start


def _pdf_used_again(objects: Mapping[int, bytes], number: int) -> bytes:
    """`number 0 R` was deleted, which is valid, and the number is something else now."""
    again = {**objects, number: b"%d 1 obj\n" % number + objects[number]}
    start = _pdf(again).index(b"\n" + again[number]) + 1
    return _pdf(again, {number: b"%010d 00001 n \n" % start})


def _stream(data: bytes, entries: bytes = b"") -> bytes:
    return b"<<%s/Length %d>>stream\n" % (entries, len(data)) + data + b"\nendstream"


def _one_page(resources: bytes, content: bytes, more: Mapping[int, bytes] = {}) -> dict[int, bytes]:  # noqa: B006
    return {
        1: b"<</Type/Catalog/Pages 2 0 R>>",
        2: b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        3: b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 300]/Contents 4 0 R/Resources<<%s>>>>"
        % resources,
        4: _stream(content),
        5: b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
        6: _stream(b"1 0 0 rg 0 0 60 40 re f", b"/Type/XObject/Subtype/Form/BBox[0 0 60 40]"),
        **more,
    }


def _look(data: bytes, page: int = 0) -> Image.Image:
    picture: Image.Image = pdfium.PdfDocument(data)[page].render(scale=1).to_pil()
    return picture.convert("RGB")


def _assert_both_are_shown(output: bytes, source: bytes, layer: bytes) -> None:
    """The two pages draw in different places, so the output is the darker of both."""
    wanted = ImageChops.darker(_look(source), _look(layer))
    assert ImageChops.difference(_look(output), wanted).getbbox() is None


# --------------------------------------------------------------------------- #
# A list in `/Resources` that is null is an empty list (`B-669`)
# --------------------------------------------------------------------------- #

LISTS: Final = (
    "ExtGState", "ColorSpace", "Pattern", "Shading", "XObject", "Font", "Properties", "ProcSet"
)  # fmt: skip
#: Every list, so that the other page always has the one that is null here.
_EVERY: Final = (
    b"/ExtGState<</G<</ca 1>>>>/ColorSpace<</C/DeviceRGB>>/Pattern<<>>/Shading<<>>"
    b"/XObject<</X 6 0 R>>/Font<</F 5 0 R>>/Properties<<>>/ProcSet[/PDF]"
)
_WHOLE: Final = {
    "page": _pdf(_one_page(_EVERY, b"/X Do BT /F 20 Tf 20 270 Td (Page words) Tj ET")),
    "stamp": _pdf(
        _one_page(_EVERY, b"q 1 0 0 1 200 0 cm /X Do Q BT /F 20 Tf 20 70 Td (Mark words) Tj ET")
    ),
}
_NULLS: Final = {"null": b"null", "missing": b"30 0 R", "null-object": b"7 0 R"}


def _with_null(side: str, name: str, value: bytes) -> bytes:
    y = 200 if side == "page" else 130
    return _pdf(
        _one_page(
            b"/%s %s" % (name.encode(), value),
            b"0 0 1 rg 100 %d 30 30 re f" % y
            + (b" BT /Own 20 Tf 150 %d Td (Null words) Tj ET" % y if name == "Font" else b""),
            {7: b"null"},
        )
    )


@pytest.mark.parametrize("kind", _NULLS)
@pytest.mark.parametrize("name", LISTS)
@pytest.mark.parametrize("side", ["page", "stamp", "both"])
def test_a_null_list_is_an_empty_list(run: _Run, side: str, name: str, kind: str) -> None:
    """Valid files. 1.5.0 ended in a traceback."""
    files = {
        each: _with_null(each, name, _NULLS[kind]) if side in (each, "both") else whole
        for each, whole in _WHOLE.items()
    }
    code, message, output = run(files["page"], files["stamp"])
    assert (code, message) == (0, "")
    _assert_both_are_shown(output, files["page"], files["stamp"])


@pytest.mark.parametrize("name", LISTS)
def test_a_null_list_of_a_page_takes_a_watermark(run: _Run, name: str) -> None:
    source = _with_null("page", name, b"null")
    code, message, output = run(source, None)
    assert (code, message) == (0, "")
    assert "Mark" in pdfium.PdfDocument(output)[0].get_textpage().get_text_range()
    assert _look(output).getpixel((105, 75)) == _look(source).getpixel((105, 75)) == (0, 0, 255)


def test_a_null_list_of_a_page_that_is_not_chosen_stays(run: _Run) -> None:
    """Both pages use one `/Resources`."""
    objects = _one_page(b"", b"0 0 1 rg 100 200 30 30 re f", {8: b"<</Font null/XObject 9 0 R>>"})
    objects[9] = b"<</X 6 0 R>>"
    objects[2] = b"<</Type/Pages/Kids[3 0 R 7 0 R]/Count 2>>"
    objects[3] = objects[7] = (
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 300]/Contents 4 0 R/Resources 8 0 R>>"
    )
    code, message, output = run(
        _pdf(dict(sorted(objects.items()))), _WHOLE["stamp"], "--pages", "1"
    )
    assert (code, message) == (0, "")
    with pikepdf.open(io.BytesIO(output)) as document:
        first, second = (page.obj.Resources for page in document.pages)
        assert "/F" in first.Font
        assert "/Font" not in second or second.Font is None
        assert list(second.XObject) == ["/X"]


# --------------------------------------------------------------------------- #
# A list that pypdf reads as null, although other readers draw with it
# --------------------------------------------------------------------------- #

_LOST: Final = "refers to resources that are missing or cannot be read"


def _wrong_generation(content: bytes, name: bytes = b"XObject", value: bytes = b"") -> bytes:
    return _pdf(_one_page(b"/%s 7 1 R" % name, content, {7: value or b"<</X 6 0 R/F 5 0 R>>"}))


def test_a_stamp_whose_drawing_would_be_lost_is_refused(run: _Run) -> None:
    layer = _wrong_generation(b"/X Do")
    assert _look(layer).getpixel((30, 280)) == (255, 0, 0)  # pdfium shows the drawing
    code, message, output = run(_WHOLE["page"], layer)
    assert (code, output) == (1, b"")
    assert message.endswith(f"could not read PDF: the page to be drawn {_LOST}")


def test_a_page_whose_words_would_be_lost_is_refused(run: _Run) -> None:
    source = _wrong_generation(b"BT /F 20 Tf 20 270 Td (Page words) Tj ET", b"Font")
    code, message, output = run(source, _WHOLE["stamp"])
    assert (code, output) == (1, b"")
    assert message == f"could not read PDF: page 1 {_LOST}"


def test_what_1_5_0_finished_is_not_refused(run: _Run) -> None:
    """The stamp has no such list, so nothing has to be put together."""
    layer = _pdf(_one_page(b"/Font<</F 5 0 R>>", b"BT /F 20 Tf 20 70 Td (Mark words) Tj ET"))
    code, message, _ = run(_wrong_generation(b"/X Do"), layer)
    assert (code, message) == (0, "")


@pytest.mark.parametrize("kind", ["used-again", "other-generation"])
@pytest.mark.parametrize("name", LISTS[:-1])
def test_an_empty_list_of_the_stamp_refuses_nothing(run: _Run, name: str, kind: str) -> None:
    """Valid files, which 1.5.0 finished: an empty list has nothing to put together."""
    named = b"/%s 7 %d R" % (name.encode(), kind == "other-generation")
    action = {7: b"<</S/URI/URI(https://example.com/)>>"}
    objects = _one_page(named, b"0 0 1 rg 100 200 30 30 re f", action)
    source = _pdf(objects) if kind == "other-generation" else _pdf_used_again(objects, 7)
    layer = _pdf(_one_page(b"/%s<<>>" % name.encode(), b"0 0 1 rg 100 130 30 30 re f"))
    code, message, output = run(source, layer)
    assert (code, message) == (0, "")
    _assert_both_are_shown(output, source, layer)


def test_a_lost_list_in_a_compressed_object_is_refused(run: _Run) -> None:
    whole, packed = io.BytesIO(_WHOLE["stamp"].replace(b"/XObject<</X 6 0 R>>", b"")), io.BytesIO()
    with pikepdf.open(whole) as document:
        page = document.pages[0].obj
        page.Resources.XObject = document.make_indirect(
            pikepdf.Dictionary(X=document.make_stream(b"0 g", Type=pikepdf.Name.XObject))
        )
        document.save(
            packed, object_stream_mode=pikepdf.ObjectStreamMode.generate, compress_streams=False
        )
    layer, count = re.subn(rb"(/XObject \d+) 0 R", rb"\1 1 R", packed.getvalue())
    assert count == 1
    code, message, output = run(_WHOLE["page"], layer)
    assert (code, output) == (1, b"")
    assert message.endswith(f"could not read PDF: the page to be drawn {_LOST}")


@pytest.mark.parametrize("body", [b"<</Type/Metadata/Old 1>>", _stream(b"data")])
@pytest.mark.parametrize("side", ["page", "stamp"])
def test_a_number_that_was_used_again_is_no_lost_list(run: _Run, side: str, body: bytes) -> None:
    at = b"0 0 1 rg 100 %d 30 30 re f" % (200 if side == "page" else 130)
    lost = _pdf_used_again(_one_page(b"/XObject 7 0 R", at, {7: body}), 7)
    files = {**_WHOLE, side: lost}
    code, message, output = run(files["page"], files["stamp"])
    assert (code, message) == (0, "")
    _assert_both_are_shown(output, files["page"], files["stamp"])


# --------------------------------------------------------------------------- #
# The commands that count the images of every page first
# --------------------------------------------------------------------------- #

_OUT: Final = ["-O", "out.pdf"]
#: All read every page, whatever `--pages` says. `ocr` does too and has a test of its own.
COUNTING: Final[dict[str, list[str]]] = {
    "watermark": ["watermark", "in.pdf", "--text", "Mark", *_OUT],
    "rotate": ["rotate", "in.pdf", "--angle", "180", *_OUT],
    "rotate-preview": ["rotate", "in.pdf", "--angle", "180", *_OUT, "--dry-run"],
}
_INFO: Final = ["info", "in.pdf", "--pages-detail"]


def _second_page(drawings: bytes, more: Mapping[int, bytes] = {}) -> dict[int, bytes]:  # noqa: B006
    """Page 2 names *drawings* as its `/XObject`. Both pages have words."""
    objects = _one_page(b"/Font<</F 5 0 R>>", b"BT /F 20 Tf 20 270 Td (Page words) Tj ET")
    objects[2] = b"<</Type/Pages/Kids[3 0 R 8 0 R]/Count 2>>"
    objects[7] = _stream(b"/X Do BT /F 20 Tf 20 200 Td (More words) Tj ET")
    objects[8] = objects[3].replace(b"4 0 R", b"7 0 R").replace(b"<</Font", b"<</XObject %s/Font")
    objects[8] %= drawings
    return {**objects, 9: b"<</X 6 0 R>>", 10: b"null", **more}


def _command(
    shell: Shell,  # noqa: F811
    folder: Path,
    source: bytes,
    arguments: list[str],
) -> tuple[int, dict[str, Any]]:
    (folder / "in.pdf").write_bytes(source)
    code, answer = _ended(shell, arguments, folder)
    payload: dict[str, Any] = json.loads(answer)
    return code, payload


@pytest.mark.parametrize("pages", ["1", "2"])
@pytest.mark.parametrize("command", COUNTING)
def test_a_drawing_that_would_be_lost_is_refused(
    shell: Shell,  # noqa: F811
    tmp_path: Path,
    command: str,
    pages: str,
) -> None:
    """1.5.0 ended in a traceback, for a page that was not chosen as well."""
    source = _pdf(_second_page(b"9 1 R"))
    assert _look(source, 1).getpixel((30, 280)) == (255, 0, 0)  # pdfium shows the drawing
    arguments = [*COUNTING[command], "--pages", pages]
    code, payload = _command(shell, tmp_path, source, arguments)
    assert code == 1
    assert payload["error"]["message"] == f"could not read PDF: page 2 {_LOST}"
    assert payload["error"]["path"] == "in.pdf"
    assert [path.name for path in tmp_path.iterdir()] == ["in.pdf"]


def test_text_recognition_checks_the_drawings_before_it_needs_an_engine(
    shell: Shell,  # noqa: F811
    tmp_path: Path,
) -> None:
    """Both pages have words, so a run that is not refused leaves them as they are."""
    for kind, source in {"lost": _pdf(_second_page(b"9 1 R")), **EMPTY}.items():
        for pages in ("1", "2"):
            for preview in ([], ["--dry-run"]):
                folder = tmp_path / f"{kind}-{pages}-{len(preview)}"
                folder.mkdir()
                arguments = ["ocr", "in.pdf", "--skip-text-pages", "--pages", pages, *_OUT]
                code, payload = _command(shell, folder, source, [*arguments, *preview])
                written = (folder / "out.pdf").exists()
                if kind == "lost":
                    assert (code, written) == (1, False), folder.name
                    message = f"could not read PDF: page 2 {_LOST}"
                    assert payload["error"]["message"] == message
                    assert payload["error"]["path"] == "in.pdf"
                else:
                    assert (code, written) == (0, not preview), (folder.name, payload)


def test_a_count_that_would_be_wrong_is_refused(shell: Shell, tmp_path: Path) -> None:  # noqa: F811
    source = _pdf(_second_page(b"9 1 R"))
    code, payload = _command(shell, tmp_path, source, _INFO)
    (item,) = payload["items"]
    assert (code, item["error"]["message"]) == (1, f"could not read PDF: page 2 {_LOST}")
    code, payload = _command(shell, tmp_path, source, _INFO[:2])  # counts nothing
    assert (code, payload["items"][0]["page_count"]) == (0, 2)


def _used_again() -> bytes:
    return _pdf_used_again(_second_page(b"9 0 R", {9: b"<</Type/Metadata/Old 1>>"}), 9)


#: Valid files whose page 2 has no drawings.
EMPTY: Final = {
    "null": _pdf(_second_page(b"null")),
    "missing": _pdf(_second_page(b"30 0 R")),
    "null-object": _pdf(_second_page(b"10 0 R")),
    "used-again": _used_again(),
}


@pytest.mark.parametrize("pages", ["1", "2"])
@pytest.mark.parametrize("command", COUNTING)
@pytest.mark.parametrize("kind", EMPTY)
def test_an_empty_list_of_drawings_does_no_harm(
    shell: Shell,  # noqa: F811
    tmp_path: Path,
    kind: str,
    command: str,
    pages: str,
) -> None:
    arguments = [*COUNTING[command], "--pages", pages]
    code, payload = _command(shell, tmp_path, EMPTY[kind], arguments)
    assert code == 0, payload
    out = tmp_path / "out.pdf"
    assert out.exists() is not command.endswith("preview")
    if out.exists():
        texts = [page.get_textpage().get_text_range() for page in pdfium.PdfDocument(out)]
        assert "Page words" in texts[0]
        assert "More words" in texts[1]
    if command == "rotate":
        with pikepdf.open(out) as document:
            turned = [int(page.obj.get("/Rotate", 0)) for page in document.pages]
        assert turned == ([180, 0] if pages == "1" else [0, 180])


@pytest.mark.parametrize("kind", EMPTY)
def test_an_empty_list_of_drawings_holds_no_image(
    shell: Shell,  # noqa: F811
    tmp_path: Path,
    kind: str,
) -> None:
    code, payload = _command(shell, tmp_path, EMPTY[kind], _INFO)
    assert (code, [page["image_count"] for page in payload["items"][0]["pages"]]) == (0, [0, 0])


# --------------------------------------------------------------------------- #
# A preview and its run, over every end of the two changes above
# --------------------------------------------------------------------------- #

_NO_LIST: Final = _pdf(_one_page(b"/Font<</F 5 0 R>>", b"BT /F 20 Tf 20 70 Td (Mark words) Tj ET"))
_NOTHING: Final = _pdf(
    {
        **_one_page(b"", b"0 g"),
        3: b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 300]/Resources null>>",
    }
)
#: Page 2 names its drawings with a wrong generation.
_LOST_2: Final = _pdf(_second_page(b"9 1 R"))
_STAMP: Final = ["stamp", "in.pdf", "--from", "from.pdf"]
_MARK: Final = ["watermark", "in.pdf", "--text", "Mark"]
_TURN: Final = ["rotate", "in.pdf", "--angle", "180", "--pages", "1"]
#: The command, the page and the stamp page, and the exit codes of the preview and of the run.
#: `stamp` and `watermark` do not read the pages in a preview, and 1.5.0 has the same previews.
ENDS: Final[dict[str, tuple[list[str], bytes, bytes, tuple[int, int], str]]] = {
    "stamp": (_STAMP, _WHOLE["page"], _WHOLE["stamp"], (0, 0), ""),
    "stamp-null-page": (_STAMP, _with_null("page", "Font", b"null"), _WHOLE["stamp"], (0, 0), ""),
    "stamp-null-stamp": (_STAMP, _WHOLE["page"], _with_null("stamp", "Font", b"null"), (0, 0), ""),
    "stamp-lost-page": (_STAMP, _wrong_generation(b"/X Do"), _WHOLE["stamp"], (0, 1), "page 1"),
    "stamp-lost-page-not-needed": (_STAMP, _wrong_generation(b"/X Do"), _NO_LIST, (0, 0), ""),
    "stamp-lost-stamp": (
        *(_STAMP, _WHOLE["page"], _wrong_generation(b"/X Do"), (0, 1)),
        "the page to be drawn",
    ),
    "stamp-lost-fonts": (
        *(_STAMP, _WHOLE["page"], _wrong_generation(b"0 g", b"Font", b"<</F 5 0 R>>"), (0, 1)),
        "the page to be drawn",
    ),
    "stamp-lost-fonts-of-page": (
        *(_STAMP, _wrong_generation(b"0 g", b"Font", b"<</F 5 0 R>>"), _WHOLE["stamp"], (0, 1)),
        "page 1",
    ),
    "stamp-lost-page-2": ([*_STAMP, "--pages", "2"], _LOST_2, _WHOLE["stamp"], (0, 1), "page 2"),
    "stamp-lost-page-not-chosen": (
        *([*_STAMP, "--pages", "1"], _LOST_2, _WHOLE["stamp"], (0, 0)),
        "",
    ),
    # No list that is put together, so nothing can get lost
    "stamp-other-entry": (
        *(_STAMP, _wrong_generation(b"0 g", b"Own"), _wrong_generation(b"0 g", b"Own"), (0, 0)),
        "",
    ),
    "stamp-no-resources": (_STAMP, _NOTHING, _WHOLE["stamp"], (0, 1), "page 1"),
    "watermark-null": (_MARK, _with_null("page", "XObject", b"null"), b"", (0, 0), ""),
    "watermark-lost": (_MARK, _wrong_generation(b"/X Do"), b"", (0, 1), "page 1"),
    "rotate-null": (_TURN, _with_null("page", "XObject", b"null"), b"", (0, 0), ""),
    "rotate-lost": (_TURN, _wrong_generation(b"/X Do"), b"", (1, 1), "page 1"),
}


@pytest.mark.parametrize("name", ENDS)
def test_a_preview_and_its_run(shell: Shell, tmp_path: Path, name: str) -> None:  # noqa: F811
    arguments, source, layer, codes, lost = ENDS[name]
    (tmp_path / "from.pdf").write_bytes(layer)
    for code, preview in zip(codes, (["--dry-run"], []), strict=True):
        ended, payload = _command(shell, tmp_path, source, [*arguments, *_OUT, *preview])
        assert ended == code, payload
        assert (tmp_path / "out.pdf").exists() is (code == 0 and not preview)
        if code:
            assert payload["error"]["message"].endswith(f"could not read PDF: {lost} {_LOST}")


# --------------------------------------------------------------------------- #
# The notes of the stamp page: links, stamps, form fields (`B-663`)
# --------------------------------------------------------------------------- #

_HELVETICA: Final = b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"


_OWN: Final = b"/Resources<</Font<</F1 %s>>>>" % _HELVETICA


def _words(text: str, x: int, y: int) -> bytes:
    return b"BT 0 g /F1 14 Tf %d %d Td (%s) Tj ET" % (x, y, text.encode())


def _form(colour: bytes, text: str) -> bytes:
    return _stream(
        colour + b" rg 0 0 100 30 re f " + _words(text, 5, 9),
        b"/Type/XObject/Subtype/Form/BBox[0 0 100 30]/Resources<</Font<</F1 %s>>>>" % _HELVETICA,
    )


def _book(
    pages: int,
    entries: bytes = _OWN,
    more: Mapping[int, bytes] = {},  # noqa: B006
    tree: bytes = b"",
    drawn: bytes = b"",
) -> bytes:
    """Pages with words of their own, at the top. *entries* and what is *drawn* are in each."""
    kids = b" ".join(b"%d 0 R" % (100 + 2 * n) for n in range(pages))
    objects = {
        1: b"<</Type/Catalog/Pages 2 0 R>>",
        2: b"<</Type/Pages/Kids[%s]/Count %d%s>>" % (kids, pages, tree),
    }
    for n in range(pages):
        place = b"/MediaBox[0 0 300 300]/Contents %d 0 R" % (101 + 2 * n)
        objects[100 + 2 * n] = b"<</Type/Page/Parent 2 0 R%s%s>>" % (place, entries)
        objects[101 + 2 * n] = _stream(_words(f"Words of page {n + 1}", 20, 270) + drawn)
    return _pdf({**objects, **more})


def _stamp(
    notes: bytes,
    more: Mapping[int, bytes] = {},  # noqa: B006
    parts: int = 1,
    drawings: int = 1,
    fonts: int = 0,
) -> bytes:
    """A stamp page with *notes*. Its fonts, parts of content and drawings are objects, and
    pypdf numbers them in this order, before the notes."""
    named = b"".join(b"/F%d %d 0 R" % (n, 60 + n) for n in range(1, fonts + 1))
    shown = b" ".join(
        b"q .5 0 0 .5 10 %d cm /D%d Do Q" % (100 + 20 * n, n) for n in range(drawings)
    )
    listed = b"".join(b"/D%d %d 0 R" % (n, 50 + n) for n in range(drawings))
    objects = {
        1: b"<</Type/Catalog/Pages 2 0 R>>",
        2: b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        3: b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 300]"
        b"/Resources<</Font<<%s>>/XObject<<%s>>>>/Contents[%s]/Annots[%s]>>"
        % (
            named or b"/F1 " + _HELVETICA,
            listed,
            b" ".join(b"%d 0 R" % (40 + n) for n in range(parts)),
            notes,
        ),
        **{40 + n: _stream(b"0 g") for n in range(parts)},
        40 + parts - 1: _stream(shown),
        **{50 + n: _form(b"0.%d .8 .%d" % (n + 1, 9 - n), f"Form {n}") for n in range(drawings)},
        **{60 + n: _HELVETICA for n in range(1, fonts + 1)},
        **more,
    }
    return _pdf(objects)


def _note(kind: str, entries: bytes = b"", x: int = 20) -> bytes:
    box = b"/F 4/Rect[%d 150 %d 180]" % (x, x + 100)
    return b"<</Type/Annot/Subtype/%s%s%s>>" % (kind.encode(), box, entries)


@pytest.mark.parametrize("pages", [1, 4])
@pytest.mark.parametrize(
    ("parts", "drawings", "shown", "fonts"),
    [(1, 1, 0, 0), (2, 1, 0, 0), (3, 3, 0, 0), (6, 4, 3, 0), (1, 3, 1, 3), (1, 2, 0, 1)],
)
def test_a_note_written_in_the_list_shows_its_own_drawing(
    run: _Run, parts: int, drawings: int, shown: int, fonts: int, pages: int
) -> None:
    """In 1.5.0 it showed another drawing, the words of a page, or nothing."""
    source = _book(pages)
    note = _note("Stamp", b"/AP<</N %d 0 R>>" % (50 + shown), 150)
    for listed, more in ((note, {}), (b"70 0 R", {70: note})):
        layer = _stamp(listed, more, parts, drawings, fonts)
        code, message, output = run(source, layer, "--force")
        assert (code, message) == (0, "")
        for page in range(pages):
            wanted = ImageChops.darker(_look(source, page), _look(layer))
            assert ImageChops.difference(_look(output, page), wanted).getbbox() is None, page


def _told(value: Any, inside: tuple[Any, ...] = (), without: tuple[str, ...] = ()) -> Any:
    """What *value* says, without numbers of objects. A page or a loop is only named."""
    if isinstance(value, pikepdf.Object) and value.is_indirect:
        if value.objgen in inside:
            return "loop"
        inside = (*inside, value.objgen)
    if isinstance(value, pikepdf.Array):
        return [_told(item, inside) for item in list(value)]
    if not isinstance(value, pikepdf.Dictionary | pikepdf.Stream):
        return float(value) if isinstance(value, int | float | Decimal) else str(value)
    if len(inside) > 1 and value.get("/Type") == "/Page":
        return "page"
    told = {
        key: _told(item, inside)
        for key, item in value.items()
        if key not in ("/P", "/Parent", "/Length", "/Filter", *without)
    }
    return (told, value.read_bytes()) if isinstance(value, pikepdf.Stream) else told


#: Every entry of a note that can name an object. `/P`, `/Popup` and `/IRT` have a test below.
_FULL: Final = _note(
    "Widget",
    b"/FT/Btn/T 20 0 R/V/On/AS/On/AP<</N<</On 21 0 R/Off 22 0 R>>/D<</On 22 0 R>>/R 21 0 R>>"
    b"/MK<</CA(x)/I 22 0 R>>/BS 23 0 R/Border 24 0 R/A 25 0 R/AA<</E 26 0 R>>/OC 27 0 R"
    b"/Contents 20 0 R",
)
_NAMED: Final = {
    20: b"(Some text)",
    21: _form(b"0 1 0", "On"),
    22: _form(b"1 0 0", "Off"),
    23: b"<</W 2/S/D/D[3 2]>>",
    24: b"[0 0 1]",
    25: b"<</S/URI/URI 28 0 R/Next 26 0 R>>",
    26: b"<</S/JavaScript/JS 29 0 R>>",
    27: b"<</Type/OCG/Name(Layer)>>",
    28: b"(https://example.com/)",
    29: _stream(b"app.beep()"),
}


@pytest.mark.parametrize("own", [False, True], ids=["in-the-list", "own-object"])
def test_all_that_a_note_names_comes_along(run: _Run, own: bool) -> None:
    rule = b"/OC<</Type/OCMD/OCGs 27 0 R/P/AnyOff>>"  # this `/P` is no page
    link = _note("Link", b"/Dest 20 0 R/QuadPoints 30 0 R/StructParent 3" + rule, 150)
    more = {**_NAMED, 30: b"[150 150 250 150 150 180 250 180]"}
    listed = b"31 0 R 32 0 R" if own else _FULL + link
    layer = _stamp(listed, {**more, 31: _FULL, 32: link} if own else more, 2)
    code, message, output = run(_book(3), layer)
    assert (code, message) == (0, "")
    with pikepdf.open(io.BytesIO(layer)) as wanted, pikepdf.open(io.BytesIO(output)) as written:
        # The number is one in the stamp file's structure, which the output does not have.
        notes = [_told(note, without=("/StructParent",)) for note in wanted.pages[0].obj.Annots]
        for page in written.pages:
            assert [_told(note, without=("/Matrix",)) for note in page.obj.Annots] == notes
            assert page.obj.Annots[1].OC.P == "/AnyOff"


@pytest.mark.parametrize("own", [False, True], ids=["in-the-list", "own-object"])
def test_a_link_to_the_stamp_page_leads_to_the_page_it_is_drawn_on(run: _Run, own: bool) -> None:
    links = [
        _note("Link", b"/Dest[3 0 R/XYZ 5 6 0]"),
        _note("Link", b"/Dest 20 0 R", 60),
        _note("Link", b"/A<</S/GoTo/D[3 0 R/Fit]>>", 100),
        _note("Link", b"/A 21 0 R", 150),
    ]
    more = {20: b"[3 0 R/Fit]", 21: b"<</S/GoTo/D 20 0 R>>"}
    listed = b"30 0 R 31 0 R 32 0 R 33 0 R" if own else b"".join(links)
    objects = {30 + n: link for n, link in enumerate(links)} if own else {}
    code, message, output = run(_book(3), _stamp(listed, {**more, **objects}))
    assert (code, message) == (0, "")
    with pikepdf.open(io.BytesIO(output)) as document:
        for page in document.pages:
            places = [note.Dest if "/Dest" in note else note.A.D for note in list(page.obj.Annots)]
            assert [place[0].objgen for place in places] == [page.obj.objgen] * 4
            assert [str(place[1]) for place in places] == ["/XYZ", "/Fit", "/Fit", "/Fit"]
            assert [float(number) for number in list(places[0])[2:]] == [5, 6, 0]
        pages = [
            found
            for found in document.objects
            if isinstance(found, pikepdf.Dictionary) and found.get("/Type") == "/Page"
        ]
        assert len(pages) == 3


def test_a_link_to_another_place_does_not_lead_to_the_page(run: _Run) -> None:
    """A page of another file, and a page that the output does not have."""
    more = {
        2: b"<</Type/Pages/Kids[3 0 R 35 0 R]/Count 2>>",
        35: b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 9 9]>>",
    }
    links = _note("Link", b"/A<</S/GoToR/F(other.pdf)/D[4/Fit]>>") + _note(
        "Link", b"/Dest[35 0 R/Fit]", 150
    )
    code, message, output = run(_book(1), _stamp(links, more))
    assert (code, message) == (0, "")
    with pikepdf.open(io.BytesIO(output)) as document:
        elsewhere, nowhere = document.pages[0].obj.Annots
        assert int(elsewhere.A.D[0]) == 4
        assert nowhere.Dest[0] is None


_HERE: Final = b"<</S/GoTo/D[3 0 R/Fit]>>"
_WEB: Final = b"<</S/URI/URI(https://example.com/)/Next "
#: What a note names, the other objects, where the notes `11` and `12` are listed after it,
#: and `9` before it. Each leads to the note's own page, or to a note on it.
BACK: Final[dict[str, tuple[bytes, dict[int, bytes]]]] = {
    "next": (b"/A" + _WEB + _HERE + b">>", {}),
    "next-list": (b"/A" + _WEB + b"[" + _HERE + b"<</S/JavaScript/JS(0)>>]>>", {}),
    "next-objects": (b"/A 20 0 R", {20: _WEB + b"21 0 R>>", 21: b"[22 0 R]", 22: _HERE}),
    "next-loop": (
        b"/A 20 0 R",
        {20: _WEB + b"21 0 R>>", 21: b"<</S/GoTo/D 22 0 R/Next 20 0 R>>", 22: b"[3 0 R/Fit]"},
    ),
    "event": (b"/AA<</U" + _HERE + b"/D 20 0 R>>", {20: _HERE}),
    "event-objects": (b"/AA 20 0 R", {20: b"<</U 21 0 R>>", 21: _HERE}),
    "hide-before": (b"/A<</S/Hide/T 9 0 R>>", {}),
    "hide-after": (b"/A<</S/Hide/T 11 0 R>>", {}),
    "hide-list": (b"/A<</S/Hide/T[9 0 R 11 0 R(name)]>>", {}),
    "hide-list-object": (b"/A<</S/Hide/T 20 0 R>>", {20: b"[12 0 R 11 0 R]"}),
    "hide-its-window": (b"/Popup 20 0 R/A<</S/Hide/T 20 0 R>>", {20: _note("Popup")}),
    "hide-object": (b"/A 20 0 R", {20: b"<</S/Hide/T[12 0 R]>>"}),
    "hide-its-window-object": (
        b"/Popup 21 0 R/A 20 0 R",
        {20: b"<</S/Hide/T 21 0 R>>", 21: _note("Popup")},
    ),
    "hide-the-window-of-another": (b"/A<</S/Hide/T 8 0 R>>", {}),
    "next-hide": (b"/A" + _WEB + b"<</S/Hide/T 11 0 R>>>>", {}),
    "used-by-another": (b"/A 7 0 R", {}),
    "in-a-stream": (
        b"/AP<</N 20 0 R>>",
        {20: _stream(b"0 g", b"/Subtype/Form/BBox[0 0 9 9]/Own" + _HERE)},
    ),
}


def _placed(document: pikepdf.Pdf, number: int) -> list[Any]:
    """What each note of a page says. A page, a note and its window are named by their place."""
    names = {page.obj.objgen: f"page {n - number}" for n, page in enumerate(document.pages)}
    notes = list(document.pages[number].obj.Annots)
    windows = {note.Popup.objgen: f"window {n}" for n, note in enumerate(notes) if "/Popup" in note}
    names |= windows
    names |= {note.objgen: f"note {n}" for n, note in enumerate(notes) if note.is_indirect}

    def told(value: Any, inside: tuple[Any, ...]) -> Any:
        if isinstance(value, pikepdf.Object) and value.is_indirect:
            if value.objgen in names and inside:
                return names[value.objgen]
            if value.objgen in inside:
                return f"up {inside[::-1].index(value.objgen)}"
        if isinstance(value, pikepdf.Object):
            inside = (*inside, value.objgen if value.is_indirect else None)
        if isinstance(value, pikepdf.Array):
            return [told(item, inside) for item in list(value)]
        if isinstance(value, pikepdf.Dictionary | pikepdf.Stream):
            without: tuple[str, ...] = ("/P", "/Length", "/Filter", "/Matrix")
            if value.get("/Type") == "/Page":
                return "a page that is not in the file"
            if value.get("/Subtype") == "/Popup":
                without = (*without, "/Parent")
            entries = {key: told(item, inside) for key, item in value.items() if key not in without}
            return (entries, value.read_bytes()) if isinstance(value, pikepdf.Stream) else entries
        return float(value) if isinstance(value, int | float | Decimal) else str(value)

    return [told(note, ()) for note in notes]


@pytest.mark.parametrize("own", [False, True], ids=["in-the-list", "own-object"])
@pytest.mark.parametrize("name", BACK)
def test_what_leads_to_the_stamp_page_or_a_note_leads_to_this_page(
    run: _Run, name: str, own: bool
) -> None:
    """In 1.5.0 it was right by chance for a note in the list, and wrong for an object."""
    entries, more = BACK[name]
    note = _note("Link", entries, 100)
    others = {
        7: b"<</S/GoTo/D[3 0 R/Fit]/Next<</S/Hide/T 11 0 R>>>>",
        8: _note("Popup", b"/Parent 9 0 R"),
        9: _note("Text", b"/NM(N9)/Popup 8 0 R"),
        11: _note("Square", b"/NM(N11)/A 7 0 R"),
        12: _note("Square", b"/NM(N12)"),
    }
    listed = b"9 0 R " + (b"10 0 R" if own else note) + b" 11 0 R 12 0 R"
    layer = _stamp(listed, {**others, **({10: note} if own else {}), **more})
    code, message, output = run(_book(3, b"/Annots[30 0 R]" + _OWN, {30: _OLD}), layer)
    assert (code, message) == (0, "")
    with pikepdf.open(io.BytesIO(layer)) as document:
        wanted = _placed(document, 0)
    assert any("page 0" in str(told) or "note " in str(told) for told in wanted)
    with pikepdf.open(io.BytesIO(output)) as document:
        for number, page in enumerate(document.pages):
            page.obj.Annots = pikepdf.Array(list(page.obj.Annots)[1:])
            assert _placed(document, number) == wanted
        pages = [
            found
            for found in document.objects
            if isinstance(found, pikepdf.Dictionary) and found.get("/Type") == "/Page"
        ]
        assert len(pages) == 3


def _answer(n: int, more: bytes = b"") -> bytes:
    return _note("Text", b"/P 3 0 R/NM(N%d)" % n + more, 20 + 60 * n)


def _window(n: int) -> bytes:
    return b"<</Type/Annot/Subtype/Popup/P 3 0 R/Rect[100 200 200 260]/Parent %d 0 R>>" % (10 + n)


_RING: Final = {
    **{
        10 + n: _answer(n, b"/IRT %d 0 R/Popup %d 0 R" % (10 + (n + 1) % 3, 20 + n))
        for n in range(3)
    },
    **{20 + n: _window(n) for n in range(3)},
}
#: What the list holds, the other objects, and how many of the notes have a window or an answer.
LINKED: Final[dict[str, tuple[bytes, dict[int, bytes], int, int]]] = {
    "windows-listed": (b"10 0 R 20 0 R 11 0 R 21 0 R 12 0 R 22 0 R", _RING, 3, 3),
    "windows-not-listed": (b"10 0 R 11 0 R 12 0 R", _RING, 3, 3),
    "windows-first": (b"22 0 R 21 0 R 20 0 R 12 0 R 11 0 R 10 0 R", _RING, 3, 3),
    "in-the-list-answers-an-object": (
        b"10 0 R" + _answer(1, b"/IRT 10 0 R/Popup 21 0 R") + b"21 0 R",
        {10: _answer(0, b"/Popup 20 0 R"), 20: _window(0), 21: _window(1)},
        *(2, 1),
    ),
    "window-in-the-note": (
        _answer(0, b"/Popup<</Type/Annot/Subtype/Popup/Rect[1 2 3 4]>>"),
        {},
        1,
        0,
    ),
    "field": (
        b"10 0 R",
        {10: _note("Widget", b"/Parent 20 0 R"), 20: b"<</FT/Tx/T(Name)/Kids[10 0 R]>>"},
        *(0, 0),
    ),
}


@pytest.mark.parametrize("name", LINKED)
def test_the_notes_of_a_page_name_each_other_and_their_page(run: _Run, name: str) -> None:
    """In 1.5.0 the windows of all pages were one, and named the note of the last page."""
    listed, more, windows, answers = LINKED[name]
    layer = _stamp(listed, more)
    code, message, output = run(_book(3), layer)
    assert (code, message) == (0, "")
    with pikepdf.open(io.BytesIO(layer)) as document:
        wanted = [str(note.Subtype) for note in document.pages[0].obj.Annots]
    seen: set[tuple[int, int]] = set()
    with pikepdf.open(io.BytesIO(output)) as document:
        for page in document.pages:
            notes = list(page.obj.Annots)
            numbers = {note.objgen for note in notes}
            assert [str(note.Subtype) for note in notes] == wanted
            assert len(numbers) == len(notes) and (0, 0) not in numbers
            assert not numbers & seen
            assert all(note.P.objgen == page.obj.objgen for note in notes)
            assert sum("/IRT" in note for note in notes) == answers
            assert all(note.IRT.objgen in numbers for note in notes if "/IRT" in note)
            assert sum("/Popup" in note for note in notes) == windows
            for note in notes:
                if "/Popup" in note:
                    assert note.Popup.Subtype == "/Popup"
                    assert note.Popup.Parent.objgen == note.objgen
                    assert note.Popup.objgen not in seen
                    numbers.add(note.Popup.objgen)
                elif note.Subtype == "/Popup":
                    assert note.Parent.Popup.objgen == note.objgen
                else:
                    assert "/Parent" not in note  # the form is not part of the page
            seen |= numbers


def test_a_list_of_notes_can_be_an_object(run: _Run) -> None:
    layer = _book(1, _OWN + b"/Annots 30 0 R", {30: b"[%s 31 0 R]" % _answer(0), 31: _answer(1)})
    code, message, output = run(_book(2), layer)
    assert (code, message) == (0, "")
    with pikepdf.open(io.BytesIO(output)) as document:
        for page in document.pages:
            assert [str(note.NM) for note in page.obj.Annots] == ["N0", "N1"]


#: Damaged or odd, and no note is lost: exit 0 now, and mostly a traceback in 1.5.0.
ODD: Final[dict[str, tuple[bytes, dict[int, bytes]]]] = {
    "entries-that-are-no-notes": (b"null 5 [1](x) 99 0 R 10 0 R", {10: _answer(0)}),
    "window-is-a-list": (b"10 0 R", {10: _answer(0, b"/Popup[]")}),
    "window-is-null": (b"10 0 R", {10: _answer(0, b"/Popup null")}),
    "window-is-empty": (b"10 0 R", {10: _answer(0, b"/Popup<<>>")}),
    "answers-itself": (b"10 0 R", {10: _answer(0, b"/IRT 10 0 R")}),
}


@pytest.mark.parametrize("name", ODD)
def test_odd_entries_do_no_harm(run: _Run, name: str) -> None:
    code, message, output = run(_book(2), _stamp(*ODD[name]))
    assert (code, message) == (0, "")
    with pikepdf.open(io.BytesIO(output)) as document:
        for page in document.pages:
            (note,) = page.obj.Annots
            assert (str(note.NM), "/Popup" in note) == ("N0", name == "window-is-empty")
            if "/Popup" in note:  # a dictionary, as other readers expect
                assert note.Popup.Parent.objgen == note.objgen


@pytest.mark.parametrize("value", [b"null", b"99 0 R", b"5", b"<</Type/Annot>>"])
def test_a_list_of_notes_that_is_none_does_no_harm(run: _Run, value: bytes) -> None:
    """First on the page, where the stamp's notes are then the only ones, then on the stamp."""
    source = _book(2, _OWN + b"/Annots " + value)
    for layer, wanted in ((_stamp(_answer(0)), ["N0"]), (source, [])):
        code, message, output = run(source, layer, "--force")
        assert (code, message) == (0, "")
        with pikepdf.open(io.BytesIO(output)) as document:
            for page in document.pages:
                if wanted:
                    assert [str(note.NM) for note in page.obj.Annots] == wanted


# --------------------------------------------------------------------------- #
# Only the chosen pages change (`B-667`)
# --------------------------------------------------------------------------- #

#: All that `merge_page` writes to, each with a name that no page uses and one that the stamp has.
#: Two drawings have a name that means something else in `/Resources` or on a page.
_INNER: Final = {
    11: b"<</F1 %s/Spare %s>>" % (_HELVETICA, _HELVETICA),
    12: b"<</D0 21 0 R/Spare 21 0 R/Font 21 0 R/Resources 21 0 R>>",
    13: b"<</G1<</ca 1>>/Spare<</ca .1>>>>",
    14: b"<</C1/DeviceGray/Spare/DeviceRGB>>",
    15: b"<</P1<</PatternType 2/Shading 22 0 R>>>>",
    16: b"<</S1 22 0 R>>",
    17: b"<</M1<</Type/OCG/Name(Page)>>>>",
    18: b"[/Text/PDF]",
    21: _form(b"0 0 1", "Page"),
    22: b"<</ShadingType 2/ColorSpace/DeviceGray/Coords[0 0 300 0]"
    b"/Function<</FunctionType 2/N 1/Domain[0 1]>>>>",
}


def _uses(y: int, colour: bytes) -> bytes:
    """Draws with a name of every list, next to each other. *colour* is one in `/C1`."""
    return (
        b" q /G1 gs 1 0 0 rg 20 %d 20 20 re f Q q /C1 cs %s sc 50 %d 20 20 re f Q" % (y, colour, y)
        + b" q /Pattern cs /P1 scn 80 %d 20 20 re f Q q 110 %d 20 20 re W n /S1 sh Q" % (y, y)
        + b" /OC /M1 BDC q 1 0 0 1 150 %d cm /D0 Do Q EMC" % y
    )


_KEYS: Final = (
    *("/Font", "/XObject", "/ExtGState", "/ColorSpace", "/Pattern", "/Shading", "/Properties"),
    "/ProcSet",
)
_ALL_NAMED: Final = b"<<%s>>" % b"".join(
    b"%s %d 0 R" % (key.encode(), 11 + n) for n, key in enumerate(_KEYS)
)
_OLD: Final = _note("Text", b"/NM(Old)", 180)
_DRAWN: Final = _uses(220, b".4")
_BARE: Final = {101 + 2 * n: _stream(b".9 g 20 %d 50 20 re f" % (270 - 20 * n)) for n in range(3)}
_SHARED_BY_4: Final = {
    "resources": _book(4, b"/Resources 30 0 R", {**_INNER, 30: _ALL_NAMED}, drawn=_DRAWN),
    "resources-inherited": _book(
        *(4, b"", {**_INNER, 30: _ALL_NAMED}, b"/Resources 30 0 R", _DRAWN),
    ),
    "resources-inherited-in-place": _book(4, b"", _INNER, b"/Resources" + _ALL_NAMED, _DRAWN),
    "each-list": _book(4, b"/Resources" + _ALL_NAMED, _INNER, drawn=_DRAWN),
}
SHARED: Final[dict[str, bytes]] = {
    "nothing": _book(3),
    "notes": _book(3, _OWN + b"/Annots 30 0 R", {30: b"[31 0 R]", 31: _OLD}),
    "notes-empty": _book(3, _OWN + b"/Annots 30 0 R", {30: b"[]"}),
    "notes-in-the-list": _book(3, _OWN + b"/Annots 30 0 R", {30: b"[%s]" % _OLD}),
    "resources": _book(3, b"/Resources 30 0 R", {**_INNER, 30: _ALL_NAMED}, drawn=_DRAWN),
    "resources-inherited": _book(
        *(3, b"", {**_INNER, 30: _ALL_NAMED}, b"/Resources 30 0 R", _DRAWN),
    ),
    "resources-inherited-in-place": _book(3, b"", _INNER, b"/Resources" + _ALL_NAMED, _DRAWN),
    "resources-empty": _book(3, b"/Resources 30 0 R", {30: b"<<>>", **_BARE}),
    "each-list": _book(3, b"/Resources" + _ALL_NAMED, _INNER, drawn=_DRAWN),
}
#: Has the names of `_INNER` in every list, and each means something else here.
_LAYER_LISTS: Final = (
    b"/Resources<</Font<</F1<</Type/Font/Subtype/Type1/BaseFont/Courier>>>>/XObject<</D0 50 0 R>>"
    b"/ExtGState<</G1<</ca .5>>>>/ColorSpace<</C1/DeviceRGB>>"
    b"/Pattern<</P1<</PatternType 2/Shading 51 0 R>>>>/Shading<</S1 51 0 R>>"
    b"/Properties<</M1<</Type/OCG/Name(Stamp)>>>>/ProcSet[/ImageC]>>"
)
_LAYER: Final = _book(
    1,
    _LAYER_LISTS + b"/Annots[%s]" % _note("Stamp", b"/NM(New)/AP<</N 50 0 R>>"),
    {
        50: _form(b"0 1 0", "Stamp"),
        51: b"<</ShadingType 2/ColorSpace/DeviceRGB/Coords[0 0 300 0]"
        b"/Function<</FunctionType 2/N 1/Domain[0 1]/C0[1 0 0]/C1[0 0 1]>>>>",
        101: _stream(_words("Words of the stamp", 20, 100) + _uses(50, b"0 .5 1")),
    },
)
_CHOICES: Final[dict[str, tuple[list[str], tuple[int, ...]]]] = {
    "page-1": (["--pages", "1"], (0,)),
    "pages-1-3-under": (["--pages", "1,3", "--position", "underlay"], (0, 2)),
    "all": ([], (0, 1, 2)),
}


def _pages(data: bytes) -> list[Any]:
    """Each page entry by entry, with what it inherits."""
    with pikepdf.open(io.BytesIO(data)) as document:
        told = []
        for page in document.pages:
            entries = _told(page.obj)
            above = page.obj.Parent.get("/Resources")
            told.append(
                entries if "/Resources" in entries else {**entries, "/Resources": _told(above)}
            )
        return told


def _assert_only_chosen_changed(
    source: bytes, output: bytes, chosen: tuple[int, ...], marks: int
) -> None:
    for number, (before, after) in enumerate(zip(_pages(source), _pages(output), strict=True)):
        if number not in chosen:
            assert after == before, number
            continue
        for key, names in (before["/Resources"] or {}).items():  # nothing that it had is gone
            now = after["/Resources"][key]
            if key == "/ProcSet":
                assert set(now) >= set(names)
            else:
                assert {name: now[name] for name in names} == names, key
        assert after.get("/Annots", [])[: len(before.get("/Annots", []))] == before.get(
            "/Annots", []
        )
        assert len(after.get("/Annots", [])) == len(before.get("/Annots", [])) + marks


@pytest.mark.parametrize("choice", _CHOICES)
@pytest.mark.parametrize("name", SHARED)
def test_only_the_chosen_pages_change(run: _Run, name: str, choice: str) -> None:
    arguments, chosen = _CHOICES[choice]
    source = SHARED[name]
    code, message, output = run(source, _LAYER, *arguments)
    assert (code, message) == (0, "")
    _assert_only_chosen_changed(source, output, chosen, 1)
    for number in chosen:
        wanted = ImageChops.darker(_look(source, number), _look(_LAYER))
        assert ImageChops.difference(_look(output, number), wanted).getbbox() is None


@pytest.mark.parametrize("name", SHARED)
def test_a_watermark_changes_only_the_chosen_pages(run: _Run, name: str) -> None:
    code, message, output = run(SHARED[name], None, "--pages", "1")
    assert (code, message) == (0, "")
    _assert_only_chosen_changed(SHARED[name], output, (0,), 0)


@pytest.mark.parametrize("name", ["notes", "resources"])
@pytest.mark.parametrize("how", ["in-place", "locked"])
def test_only_the_chosen_pages_change_in_place_and_with_a_password(
    shell: Shell,  # noqa: F811
    tmp_path: Path,
    how: str,
    name: str,
) -> None:
    source, out = SHARED[name], tmp_path / ("in.pdf" if how == "in-place" else "out.pdf")
    (tmp_path / "from.pdf").write_bytes(_LAYER)
    given, place = source, ["--in-place", "--no-backup"]
    if how == "locked":
        locked, encryption = io.BytesIO(), pikepdf.Encryption(user="u", owner="o", R=6)
        with pikepdf.open(io.BytesIO(source)) as document:
            document.save(locked, encryption=encryption)
        given = locked.getvalue()
        (tmp_path / "word").write_text("u")
        (tmp_path / "word").chmod(0o600)
        place = [*_OUT, "--password-file", "word", "--allow-decrypted-output"]
    code, payload = _command(shell, tmp_path, given, [*_STAMP, "--pages", "2", *place])
    assert code == 0, payload
    _assert_only_chosen_changed(source, out.read_bytes(), (1,), 1)


@pytest.mark.parametrize("name", ["resources", "resources-inherited", "each-list"])
def test_pages_that_shared_a_list_share_its_copy(run: _Run, name: str) -> None:
    """With a copy for each page, the file could grow with pages times names."""
    code, message, output = run(SHARED[name], _LAYER)
    assert (code, message) == (0, "")
    with pikepdf.open(io.BytesIO(output)) as document:
        for key in _KEYS[:-1]:
            numbers = {page.obj.Resources[key].objgen for page in document.pages}
            assert len(numbers) == 1 and (0, 0) not in numbers, key


@pytest.mark.parametrize("name", ["resources", "resources-inherited", "each-list"])
def test_pages_of_different_sizes_share_a_copy(run: _Run, name: str) -> None:
    """`watermark` adds one layer for each size. Page 4 is not chosen."""
    first, *rest = _SHARED_BY_4[name].split(b"/MediaBox[0 0 300 ")
    source = first + b"".join(
        b"/MediaBox[0 0 %d " % (300 + n) + each for n, each in enumerate(rest)
    )
    code, message, output = run(source, None, "--pages", "1-3")
    assert (code, message) == (0, "")
    _assert_only_chosen_changed(source, output, (0, 1, 2), 0)
    with pikepdf.open(io.BytesIO(output)) as document:
        numbers = {page.obj.Resources.Font.objgen for page in list(document.pages)[:3]}
        assert len(numbers) == 1 and (0, 0) not in numbers


@pytest.mark.parametrize("order", [(1, 2, 3), (3, 2, 1)])
@pytest.mark.parametrize("name", ["resources", "resources-inherited-in-place", "each-list"])
def test_a_layer_for_each_page_shares_a_copy(
    tmp_path: Path, name: str, order: tuple[int, ...]
) -> None:
    """As `ocr` adds them. The first and the last have other lists, and page 4 gets none."""
    source, engine, stream = _SHARED_BY_4[name], PypdfStructureAdapter(), io.BytesIO()
    words = _pdf(_one_page(b"/Font<</F1 5 0 R>>", _words("Words", 20, 100)))
    drawing = _pdf(_one_page(b"/XObject<</D0 6 0 R>>", b"q 1 0 0 1 20 100 cm /D0 Do Q"))
    layers = dict(zip(order, (words, _LAYER, drawing), strict=True))
    (tmp_path / "in.pdf").write_bytes(source)
    with engine.open_document(tmp_path / "in.pdf") as document:
        writer = engine.new_writer()
        writer.append_pages(document, [1, 2, 3, 4])
        for page in order:
            engine.composite_layer(writer, layer=layers[page], pages=[page], position="overlay")
        # Each original is kept with its copy, or a new object could get the same `id`.
        assert all(id(original) == key for key, (original, _) in writer._copies.items())
        made = [pair for pair in writer._copies.values() if pair[0] is not pair[1]]
        assert not {id(original) for original, _ in made} & {id(copy) for _, copy in made}
        writer.write(stream)
    output = stream.getvalue()
    with pikepdf.open(io.BytesIO(output)) as document:
        for key, having in (("/Font", order[:2]), ("/XObject", order[1:])):
            numbers = {document.pages[page - 1].obj.Resources[key].objgen for page in having}
            assert len(numbers) == 1 and (0, 0) not in numbers, key
        document.pages[order[1] - 1].obj.Annots = pikepdf.Array()
        changed = io.BytesIO()
        document.save(changed)
    _assert_only_chosen_changed(source, changed.getvalue(), (0, 1, 2), 0)
    for page, layer in layers.items():
        wanted = ImageChops.darker(_look(source, page - 1), _look(layer))
        assert ImageChops.difference(_look(output, page - 1), wanted).getbbox() is None, page


@pytest.mark.parametrize(
    "value", [b"100 0 R", b"2 0 R", b"30 0 R", b"<</Font 100 0 R>>", b"31 0 R"]
)
@pytest.mark.parametrize("inherited", [False, True])
def test_resources_that_are_another_object_do_no_harm(
    run: _Run, value: bytes, inherited: bool
) -> None:
    """Damaged: the page itself, the page tree, a note, or a dictionary that is its own list."""
    more, entry = {30: _OLD, 31: b"<</Font 31 0 R>>"}, b"/Resources " + value
    on_page, on_tree = (b"", entry) if inherited else (entry, b"")
    source = _book(2, b"/Annots[30 0 R]" + on_page, more, on_tree)
    code, message, output = run(source, None)
    assert (code, message) == (0, "")
    with pikepdf.open(io.BytesIO(output)) as document:
        assert len(document.pages) == 2
    texts = [page.get_textpage().get_text_range() for page in pdfium.PdfDocument(output)]
    assert [("Mark" in text, f"page {n}" in text) for n, text in enumerate(texts, 1)] == [
        (True, True),
        (True, True),
    ]


# --------------------------------------------------------------------------- #
# The other commands that build their output with `append_pages`
# --------------------------------------------------------------------------- #


def test_a_damaged_rectangle_of_another_note_does_no_harm(
    shell: Shell,  # noqa: F811
    run: _Run,
    tmp_path: Path,
) -> None:
    """A link of page 1 hides note 21 of page 2, whose rectangle is damaged. Note 22 is sound."""
    page = b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 300]/Contents %d 0 R%s/Annots[%s]>>"
    source = _pdf(
        {
            1: b"<</Type/Catalog/Pages 2 0 R>>",
            2: b"<</Type/Pages/Kids[3 0 R 4 0 R]/Count 2>>",
            3: page % (5, _OWN, b"20 0 R 22 0 R"),
            4: page % (6, _OWN, b"21 0 R"),
            5: _stream(_words("Page 1", 20, 250)),
            6: _stream(_words("Page 2", 20, 250)),
            20: _note("Link", b"/A<</S/Hide/T 21 0 R>>"),
            21: b"<</Subtype/Widget/FT/Tx/T(t)/Rect[35 0 R 0 9 9]>>",
            22: _note("Stamp", b"/AP<</N 50 0 R>>", 150),
            35: b"}",
            50: _form(b"1 0 0", "Sound"),
        }
    )
    code, payload = _command(shell, tmp_path, source, ["extract", "in.pdf", "--pages", "1", *_OUT])
    assert code == 0, payload
    output = (tmp_path / "out.pdf").read_bytes()
    assert _look(output).getpixel((155, 145)) == (255, 0, 0)
    assert ImageChops.difference(_look(output), _look(source)).getbbox() is None
    code, message, output = run(_book(1), source, "--force")
    assert (code, message) == (0, "")
    assert _look(output).getpixel((155, 145)) == (255, 0, 0)


def _copied(source: bytes, folder: Path, **settings: bool) -> bytes:
    (folder / "in.pdf").write_bytes(source)
    engine, stream = PypdfStructureAdapter(), io.BytesIO()
    with engine.open_document(folder / "in.pdf") as document:
        writer = engine.new_writer()
        writer.append_pages(document, [1], **settings)
        writer.write(stream)
    return stream.getvalue()


def test_only_a_page_to_be_drawn_is_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without `to_draw` nothing is checked, and with it a good page gives the same bytes."""
    lost = _wrong_generation(b"/X Do")
    with pytest.raises(FailureError, match=f"the page to be drawn {_LOST}"):
        _copied(lost, tmp_path, to_draw=True)
    wanted = {
        source: _copied(source, tmp_path, to_draw=True) for source in (_LAYER, SHARED["notes"])
    }
    checked: list[object] = []
    monkeypatch.setattr(pypdf_structure, "_refuse_lost_lists", lambda *said: checked.append(said))
    for source, data in wanted.items():
        assert _copied(source, tmp_path) == data
    assert b"/X" in _copied(lost, tmp_path)
    assert checked == []
