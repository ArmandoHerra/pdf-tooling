"""PDF-190 -- a damaged file keeps its text or is refused, and never loses it without an error.

pypdf 7.2.0 still opens some files whose objects it cannot read any more, and 1.6 then wrote a
PDF without their text and exited 0. The product reads again what 1.5.0 read (a filter's short
name, a vertical tab in hex data, a file over 75 MB without a usable index) and refuses the rest,
but not what 1.5.0 lost as well. Files nested about 490 levels deep are all refused, valid ones
too. Two pypdf functions are replaced for that, and some of its warnings and errors are read. None
of it is a public contract, so the tests marked *contract* fail if pypdf changes one of them.

Every command runs in a child process, one after another: what the product changes in pypdf lasts as
long as the process. One test shows that a process for each command gives the same.
"""

from __future__ import annotations

import ast
import base64
import gc
import hashlib
import importlib
import inspect
import io
import json
import logging
import os
import struct
import subprocess
import sys
import tracemalloc
import weakref
import zlib
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, Final

import pikepdf
import pypdf
import pypdf.filters  # pypdf 7 loads it late: each test must also pass alone
import pypdfium2 as pdfium  # type: ignore[import-untyped]
import pytest
from test_pdf190_typed_pypdf_read_errors import Shell, shell  # noqa: F401  (a fixture)

from pdf_tooling.adapters import pypdf_structure
from pdf_tooling.errors import FailureError
from pdf_tooling.ports.structure import require_composite

# --------------------------------------------------------------------------- #
# Fixtures: raw bytes, because no PDF library writes these shapes
# --------------------------------------------------------------------------- #

TEXTS: Final = ["Hello words", "Second page"]
_Encode = Callable[[bytes], bytes]


def _hex(separator: bytes) -> _Encode:
    def encode(data: bytes) -> bytes:
        digits = data.hex().encode()
        return digits[:4] + separator + digits[4:] + b">"

    return encode


def _lzw(data: bytes) -> bytes:
    bits = count = 0
    for start in range(0, len(data), 200):  # a clear code before the codes grow past 9 bits
        for code in (256, *data[start : start + 200]):
            bits, count = bits << 9 | code, count + 9
    bits, count = bits << 9 | 257, count + 9
    return (bits << (-count % 8)).to_bytes((count + 7) // 8, "big")


def _run_length(data: bytes) -> bytes:
    parts = (data[start : start + 128] for start in range(0, len(data), 128))
    return b"".join(bytes([len(part) - 1]) + part for part in parts) + b"\x80"


#: The seven short names: ``(full name, encoder)``. The last two hold images, not text.
NAMES: Final[dict[bytes, tuple[bytes, _Encode]]] = {
    b"/Fl": (b"/FlateDecode", zlib.compress),
    b"/AHx": (b"/ASCIIHexDecode", _hex(b" ")),
    b"/A85": (b"/ASCII85Decode", lambda data: base64.a85encode(data) + b"~>"),
    b"/LZW": (b"/LZWDecode", _lzw),
    b"/RL": (b"/RunLengthDecode", _run_length),
    b"/DCT": (b"/DCTDecode", bytes),
    b"/CCF": (b"/CCITTFaxDecode", bytes),
}
#: How a stream is packed: ``(filter, encoder)``. pypdf 7.2.0 reads neither of the last two.
_Packing = tuple[bytes, _Encode]
SOUND: Final[_Packing] = (b"/FlateDecode", zlib.compress)
UNREADABLE: Final[_Packing] = (b"/Nope", zlib.compress)
PACKINGS: Final[dict[str, _Packing]] = {
    **{name[1:].decode(): (name, encode) for name, (_, encode) in list(NAMES.items())[:5]},
    "tab": (b"/ASCIIHexDecode", _hex(b"\x0b")),
}


def _stream(data: bytes, extra: bytes = b"") -> bytes:
    length = b"" if b"/Length" in extra else b"/Length %d" % len(data)
    return b"<<%s%s>>\nstream\n" % (extra, length) + data + b"\nendstream"


def _show(text: str) -> bytes:
    return _stream(b"BT /F1 24 Tf 72 700 Td (%s) Tj ET" % text.encode())


def _page(contents: bytes) -> bytes:
    head = b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents "
    return head + contents + b"/Resources<</Font<</F1 5 0 R>>>>>>"


#: Object 6 is the first page's list of contents. The tests move it to an object stream: a file
#: that loses it has lost "Hello words". Object 8 is what an older version of the list names.
CONTENTS: Final = 6
_XMP: Final = (
    b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/'
    b'22-rdf-syntax-ns#"><rdf:Description rdf:about=""/></rdf:RDF></x:xmpmeta>'
)
BODIES: Final[dict[int, bytes]] = {
    1: b"<</Type/Catalog/Pages 2 0 R/Outlines 10 0 R/Metadata 13 0 R>>",
    2: b"<</Type/Pages/Kids[3 0 R 4 0 R]/Count 2>>",
    3: _page(b"6 0 R"),
    4: _page(b"9 0 R"),
    5: b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    CONTENTS: b"[7 0 R]",
    7: _show(TEXTS[0]),
    8: _show("Older words"),
    9: _show(TEXTS[1]),
    10: b"<</Type/Outlines/First 11 0 R/Last 11 0 R/Count 1>>",
    11: b"<</Title(B)/Parent 10 0 R/Dest[3 0 R/Fit]>>",
    12: b"<</Title(T)>>",
    13: _stream(_XMP, b"/Type/Metadata/Subtype/XML"),
    14: b"/ObjStm",
}
OLDER: Final = b"[8 0 R]"
_TRAILER: Final = b"/Size 40/Root 1 0 R/Info 12 0 R"
_Rows = dict[int, tuple[int, int, int]]


class _File:
    """A PDF written piece by piece. ``rows`` holds what a cross-reference table would say."""

    def __init__(self, bodies: Mapping[int, bytes]) -> None:
        self.out = bytearray(b"%PDF-1.7\n")
        self.rows: _Rows = {0: (0, 0, 65535)}
        for number, body in bodies.items():
            self.put(number, body)

    def put(self, number: int, body: bytes) -> int:
        self.rows[number] = (1, len(self.out), 0)
        self.out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
        return self.rows[number][1]

    def pack(
        self,
        members: Mapping[int, bytes],
        packing: _Packing = SOUND,
        kind: bytes = b"/Type/ObjStm",
        reverse: bool = False,
    ) -> None:
        """Put *members* in object stream 20; *reverse* gives their offsets out of order."""
        heads, data = [], b""
        for index, (number, body) in enumerate(members.items()):
            heads.append(b"%d %d " % (number, len(data)))
            data += body + b" "
            self.rows[number] = (2, 20, len(members) - 1 - index if reverse else index)
        head = b"".join(reversed(heads) if reverse else heads)
        extra = kind + b"/N %d/First %d/Filter" % (len(members), len(head)) + packing[0]
        self.put(20, _stream(packing[1](head + data), extra))

    def table_stream(
        self, number: int, packing: _Packing = SOUND, numbers: Iterable[int] = (), more: bytes = b""
    ) -> int:
        start = len(self.out)
        self.rows[number] = (1, start, 0)
        chosen = sorted(numbers or self.rows)
        index = b"".join(b"%d 1 " % n for n in chosen)
        data = packing[1](b"".join(struct.pack(">BIH", *self.rows[n]) for n in chosen))
        extra = b"/Type/XRef/W[1 4 2]/Index[%s]%s%s/Filter%s" % (index, _TRAILER, more, packing[0])
        return self.put(number, _stream(data, extra))

    def table(self, numbers: Iterable[int], more: bytes = b"", rows: bytes = b"") -> int:
        start = len(self.out)
        for n in sorted(numbers):
            rows += b"%d 1\n%010d 00000 n \n" % (n, self.rows[n][1])
        self.out += b"xref\n0 1\n0000000000 65535 f \n" + rows
        self.out += b"trailer\n<<%s%s>>\n" % (_TRAILER, more)
        return start

    def end(self, start: int) -> bytes:
        return bytes(self.out + b"startxref\n%d\n%%%%EOF\n" % start)


def _numbered(moved: int = CONTENTS) -> dict[int, bytes]:
    return {number: body for number, body in BODIES.items() if number != moved}


def ordinary(packing: _Packing = SOUND, moved: int = CONTENTS, **pack: Any) -> bytes:
    """One table. Object *moved* is in an object stream."""
    file = _File(_numbered(moved))
    file.pack({moved: BODIES[moved], 21: b"null"}, packing, **pack)
    return file.end(file.table_stream(30))


def prev(
    packing: _Packing = SOUND,
    *,
    older: bool = False,
    slip: int = 0,
    pad: int = 0,
    more: bytes = b"",
) -> bytes:
    """Two tables. Only the older one, packed as *packing*, says where the list of contents is.

    With *older*, the file starts with an older list, which pypdf finds when it searches the file.
    *slip* moves ``startxref``, *pad* adds that many bytes, and *more* is for the older table.
    """
    file = _File(_numbered())
    if older:
        file.put(CONTENTS, OLDER)
        file.put(CONTENTS, BODIES[CONTENTS])
    else:
        file.pack({CONTENTS: BODIES[CONTENTS]})
    first = file.table_stream(30, packing, (), more)
    if pad:
        file.put(23, _stream(b"0" * pad))
    file.put(12, BODIES[12])
    file.out[-1:] = b"\r\n"  # with a slip of -1, startxref is between the two
    newer = {12} if pad else set(_numbered())
    return file.end(file.table(newer, b"/Prev %d" % first) + slip)


def hybrid(packing: _Packing = SOUND, *, free: bytes | None = None, more: bytes = b"") -> bytes:
    """A plain table with ``/XRefStm``. Only that stream says where the list of contents is.

    *free* is the generation under which the plain table lists it as a free object. *more* goes
    into the dictionary of that stream.
    """
    file = _File(_numbered())
    file.pack({CONTENTS: BODIES[CONTENTS]})
    hidden = file.table_stream(30, packing, {CONTENTS, 20}, more)
    row = b"%d 1\n0000000000 %s f \n"
    rows = b"" if free is None else row % (CONTENTS, free) + row % (20, free)
    return file.end(file.table(_numbered(), b"/XRefStm %d" % hidden, rows))


def rebuilt(packing: _Packing = SOUND, *, older: bool = False) -> bytes:
    """No table can be found, so pypdf looks for the objects itself."""
    file = _File(_numbered())
    if older:
        file.put(CONTENTS, OLDER)
    file.pack({CONTENTS: BODIES[CONTENTS]}, packing)
    file.table(_numbered())
    return file.end(7).replace(b"xref\n0 1", b"xxxx\n0 1")


def other_generation() -> bytes:
    """A page names generation 1 of an object, which is a real null. Generation 0 is in a stream
    that pypdf ignores, but nothing here needs it."""
    page = BODIES[4].replace(b"/Type/Page", b"/Type/Page/Tabs 11 1 R")
    file = _File({**_numbered(11), 4: page})
    file.out += b"11 1 obj\nnull\nendobj\n"
    file.pack({11: BODIES[11], 21: b"null"}, kind=b"")
    return file.end(file.table_stream(30))


def looped() -> bytes:
    """The table's ``/Prev`` points to the table itself. Nothing is lost."""
    file = _File(BODIES)
    return file.end(file.table(BODIES, b"/Prev %d" % len(file.out)))


def slipped(data: bytes) -> bytes:
    """*data* with ``startxref`` one byte too low: between the two bytes of a line break."""
    assert data.count(b"\nxref\n") == 1
    return data.replace(b"\nxref\n", b"\r\nxref\n")


LONG: Final = 2000
#: Two valid ways to write a table's stream that pypdf cannot read, in 1.5.0 either.
NO_FILTER: Final[tuple[_Packing, bytes]] = ((b" null", bytes), b"")
LENGTH_ELSEWHERE: Final[tuple[_Packing, bytes]] = (SOUND, b"/Length 15 0 R")


def unneeded(key: bytes, form: tuple[_Packing, bytes]) -> bytes:
    """The newest table names every object. *key* names one more table, in an unreadable *form*."""
    packing, more = form
    length = 0
    while True:  # object 15 gives the length of what comes after it, so try until it is right
        file = _File({**BODIES, 15: b"%d" % length})
        other = file.table_stream(30, packing, (), more)
        written = bytes(file.out[other:])
        found = written.index(b"endstream") - written.index(b"stream\n") - len(b"stream\n") - 1
        if found == length:
            return file.end(file.table([*BODIES, 15], key + b" %d" % other))
        length = found


def wrong_numbers(pad: int = 0) -> bytes:
    """The table starts at 1, not 0, and one offset is wrong, so pypdf searches the file. *pad*
    adds a comment of that many bytes."""
    file = _File(BODIES)
    file.out += b"%" + b"0" * pad + b"\n"
    start = len(file.out)
    rows = [b"%010d 00000 n \n" % file.rows[n][1] for n in BODIES]
    rows[4] = b"%010d 00000 n \n" % (file.rows[5][1] + 3)
    file.out += b"xref\n1 %d\n0000000000 65535 f \n" % (len(BODIES) + 1) + b"".join(rows)
    file.out += b"trailer\n<<%s>>\n" % _TRAILER
    return file.end(start)


def no_older_table() -> bytes:
    """``/Prev`` points into a comment, so pypdf searches the file."""
    file = _File(BODIES)
    nowhere = len(file.out)
    file.out += b"%" * 100 + b"\n"
    return file.end(file.table(BODIES, b"/Prev %d" % (nowhere + 1)))


def looped_reference(key: bytes) -> bytes:
    """A hybrid file. *key* in its trailer names a stream that gives itself as its length."""
    file = _File(BODIES)
    file.put(23, b"<</Length 23 0 R>>stream\nx\nendstream")
    hidden = file.table_stream(30, numbers={0})
    more = key + b" 23 0 R/XRefStm %d" % hidden
    return file.end(file.table([*BODIES, 23], more))


def long_stream(length: bytes) -> bytes:
    """No table can be found, so pypdf reads every object. One is a stream of 2,000 bytes, and
    *length* is what it says about that."""
    file = _File(BODIES)
    file.put(23, b"<<%s>>stream\n" % length + b"0" * LONG + b"\nendstream")
    file.table([])
    return file.end(7).replace(b"xref\n0 1", b"xxxx\n0 1")


def old_metadata(reverse: bool = True) -> bytes:
    """Two old sets of metadata that nothing names, in one object stream."""
    file = _File(BODIES)
    old = b"<</Title(Old)/Author(Somebody)>>"
    file.pack({21: old, 22: old, 24: b"null"}, reverse=reverse)
    return file.end(file.table_stream(30))


def metadata(packing: _Packing) -> bytes:
    """The XMP packet is stored as *packing*."""
    extra = b"/Type/Metadata/Subtype/XML/Filter" + packing[0]
    file = _File({**BODIES, 13: _stream(packing[1](_XMP), extra)})
    return file.end(file.table(file.rows.keys() - {0}))


def locked(data: bytes, streams: str = "generate", **save: Any) -> bytes:
    buffer = io.BytesIO()
    options = pikepdf.Encryption(user="u", owner="o", **{"R": 6, **save})
    with pikepdf.open(io.BytesIO(data)) as pdf:
        pdf.save(
            buffer,
            encryption=options,
            object_stream_mode=pikepdf.ObjectStreamMode[streams],
            compress_streams=False,
            fix_metadata_version=False,
        )
    return buffer.getvalue()


def locked_untyped() -> bytes:
    """The dictionary of an object stream is not encrypted, so its ``/Type`` can be changed."""
    data = locked(ordinary())
    assert data.count(b"/Type /ObjStm") == 1
    return data.replace(b"/Type /ObjStm", b"/Type /ObjStx")


# --------------------------------------------------------------------------- #
# The runner
# --------------------------------------------------------------------------- #

GOOD: Final = looped().replace(TEXTS[0].encode(), b"Other words")
GOOD_TEXTS: Final = ["Other words", TEXTS[1]]
#: ``name: (arguments, the text of every page they write)``. ``rotate`` replaces its input.
_OUT: Final = ["-O", "out.pdf"]
COMMANDS: Final[dict[str, tuple[list[str], list[str]]]] = {
    "extract": (["extract", "in.pdf", "--pages", "1", *_OUT], TEXTS[:1]),
    "rotate": (
        ["rotate", "in.pdf", "--pages", "1", "--angle", "90", "--in-place", "--no-backup"],
        TEXTS,
    ),
    "merge": (["merge", "in.pdf", "good.pdf", *_OUT], TEXTS + GOOD_TEXTS),
    "split": (["split", "in.pdf", "--every", "1", "--out-dir", "out"], TEXTS),
    "watermark": (["watermark", "in.pdf", "--text", "W", *_OUT], TEXTS),
    "stamp-from": (["stamp", "good.pdf", "--from", "in.pdf", *_OUT], TEXTS[:1] * 2),
    "meta-set": (["meta", "set", "in.pdf", "--title", "N", *_OUT], TEXTS),
    "compress": (["compress", "in.pdf", "--images", "recompress", *_OUT], TEXTS),
}

#: ``extract``, and ``rotate``, which replaces its input.
FIRST_TWO: Final = list(COMMANDS)[:2]


def _texts(data: bytes) -> list[str]:
    document = pdfium.PdfDocument(data)
    try:
        return [page.get_textpage().get_text_range() for page in document]
    finally:
        document.close()


class _Done:
    def __init__(self, code: int, payload: dict[str, Any], stderr: str, files: dict[str, bytes]):
        self.code, self.payload, self.stderr, self.files = code, payload, stderr, files

    @property
    def message(self) -> str:
        first = (self.payload.get("items") or self.payload.get("documents") or [{}])[0]
        found = self.payload.get("error") or first.get("error") or first
        return str(found["message"])


@pytest.fixture
def run(shell: Shell, tmp_path: Path) -> Callable[..., _Done]:  # noqa: F811
    """One command in the child process. ``files`` holds what it wrote or changed."""

    def call(
        data: bytes, arguments: list[str], *flags: str, alone: bool = False, **settings: int
    ) -> _Done:
        before = {"in.pdf": data, "good.pdf": GOOD, "password": b"u"}
        for name, content in before.items():
            (tmp_path / name).write_bytes(content)
        verbs = 2 if arguments[0] == "meta" else 1
        argv = [*arguments[:verbs], *flags, "-o", "json", *arguments[verbs:]]
        if alone:
            env = {k: v for k, v in os.environ.items() if not k.startswith("PDF_TOOLING_")}
            done = subprocess.run(
                [sys.executable, "-m", "pdf_tooling", *argv],
                cwd=tmp_path,
                env={**env, "HOME": str(tmp_path), "NO_COLOR": "1"},
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )
        else:
            done = shell(argv, tmp_path, **settings)
        assert "Traceback" not in done.stderr, done.stderr
        files = {}
        for path in sorted(p for p in tmp_path.rglob("*") if p.is_file()):
            name = str(path.relative_to(tmp_path))
            if before.get(name) != path.read_bytes():
                files[name] = path.read_bytes()
            path.unlink()
        return _Done(done.returncode, json.loads(done.stdout), done.stderr, files)

    return call


_Run = Callable[..., _Done]


def _assert_texts(done: _Done, wanted: list[str]) -> None:
    assert done.code == 0, done.message
    pages = [text for data in done.files.values() for text in _texts(data)]
    assert len(pages) == len(wanted)
    for page, text in zip(pages, wanted, strict=True):
        assert text in page
        assert "Older" not in page


# --------------------------------------------------------------------------- #
# AC10 -- what 1.5.0 read is read again, with its text
# --------------------------------------------------------------------------- #

#: By the place where pypdf 7.2.0 meets the packing. It loses the text in all but the first.
PLACES: Final[dict[str, Callable[[_Packing], bytes]]] = {
    "ordinary": ordinary,
    "prev": prev,
    "prev-older": lambda packing: prev(packing, older=True),
    "hybrid": hybrid,
    "rebuilt": rebuilt,
    "rebuilt-older": lambda packing: rebuilt(packing, older=True),
}
_KEPT: Final = [
    *((place, packing, "extract") for place in PLACES for packing in ("Fl", "tab")),
    *(("prev", "Fl", command) for command in COMMANDS if command != "extract"),
    *(("rebuilt-older", "tab", command) for command in COMMANDS if command != "extract"),
]


@pytest.mark.parametrize(("place", "packing", "command"), _KEPT)
def test_ac10_the_text_is_kept(run: _Run, place: str, packing: str, command: str) -> None:
    arguments, wanted = COMMANDS[command]
    _assert_texts(run(PLACES[place](PACKINGS[packing]), arguments), wanted)


_PROBE: Final = """
import json, sys
import pdf_tooling.adapters.pypdf_structure
early = "pypdf" in sys.modules
import pypdf
from pypdf.generic import EncodedStreamObject, NameObject
def decode(name, data):
    stream = EncodedStreamObject()
    stream._data = bytes.fromhex(data)
    stream[NameObject("/Filter")] = NameObject(name)
    try:
        return stream.get_data().hex()
    except Exception as error:
        return type(error).__name__
cases = json.load(sys.stdin)
def look():
    return [decode(*case) for case in cases], repr(pypdf.get_configuration())
before = look()
assert before == look(), "importing the adapter changed pypdf"
for _ in range(2):
    try:
        pdf_tooling.adapters.pypdf_structure._reader_class()("no such file")
    except FileNotFoundError:
        pass
print(json.dumps([early, before, look()]))
"""


@pytest.fixture(scope="module")
def probe() -> tuple[dict[str, str], dict[str, str]]:
    """Every case, decoded by pypdf before the product changed it, and after."""
    cases = {}
    for short, (full, encode) in NAMES.items():
        data = encode(_XMP).hex()
        cases[short.decode()] = (short.decode(), data)
        cases[full.decode()] = (full.decode(), data)
    for byte in range(256):
        cases[f"byte {byte}"] = ("/ASCIIHexDecode", (b"41" + bytes([byte]) + b"42>").hex())
    done = subprocess.run(
        [sys.executable, "-c", _PROBE],
        input=json.dumps(list(cases.values())),
        capture_output=True,
        text=True,
        check=True,
    )
    early, (before, limits), (after, limits_after) = json.loads(done.stdout)
    assert not early, "importing the adapter loaded pypdf"
    assert limits == limits_after
    return dict(zip(cases, before, strict=True)), dict(zip(cases, after, strict=True))


def test_contract_short_names_and_the_vertical_tab_are_read(
    probe: tuple[dict[str, str], dict[str, str]],
) -> None:
    before, after = probe
    for short, (full, _) in NAMES.items():
        assert after[short.decode()] == after[full.decode()] == before[full.decode()]
        if short not in (b"/DCT", b"/CCF"):
            assert after[short.decode()] == _XMP.hex()
    assert after["byte 11"] == b"AB".hex()
    changed = {case for case in before if before[case] != after[case]}
    assert changed == {name.decode() for name in NAMES} | {"byte 11"}


def test_contract_pypdf_still_refuses_them_itself(
    probe: tuple[dict[str, str], dict[str, str]],
) -> None:
    """If this fails, pypdf reads them again and the product no longer has to change it."""
    before, _ = probe
    assert {before[name.decode()] for name in NAMES} == {"DeprecationError"}
    assert before["byte 11"] == "PdfStreamError"


_TABS: Final = [
    b"4\x0b1\x0b4 2>",
    b"\x0b414\n>junk",
    b"41 42\x0b",
    b"\x0b>",
    b"4\x0b1x>",
    b"\x0b\0 4 1 4 2 4>",
]


@pytest.mark.parametrize("size", [1, 2, 3, 1 << 20])
def test_ac10_hex_data_in_pieces_is_read_as_a_whole(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, size: int
) -> None:
    pypdf_structure._reader_class()
    monkeypatch.setattr(pypdf_structure, "_HEX_PIECE", size)

    def decoded(data: bytes) -> tuple[str, list[str]]:
        caplog.clear()
        try:
            return pypdf.filters.ASCIIHexDecode.decode(data).hex(), caplog.messages[:]
        except pypdf.errors.PdfStreamError as error:
            return str(error), []

    for data in _TABS:
        assert decoded(data) == decoded(data.replace(b"\x0b", b""))  # the last is pypdf's own


def test_ac10_a_vertical_tab_costs_no_more_memory_than_pypdf_uses() -> None:
    """pypdf 7.1.1 fixed the memory use of its hex decoder (CVE-2026-145079)."""
    pypdf_structure._reader_class()
    peaks = []
    for first in (b"41", b"4\x0b"):
        data = first + b"41" * (4 << 20) + b">"
        tracemalloc.start()
        pypdf.filters.ASCIIHexDecode.decode(data)
        peaks.append(tracemalloc.get_traced_memory()[1])
        tracemalloc.stop()
    assert peaks[1] <= peaks[0]


# --------------------------------------------------------------------------- #
# AC11 -- what cannot be read safely is refused, and nothing is written
# --------------------------------------------------------------------------- #

_DAMAGED: Final = "could not read PDF: the file is damaged, and "
_ADVICE: Final = "run `repair` on it first, then check that its output is complete"
#: An object stream that is not one. pypdf reads its objects as null; 1.5.0 failed.
REFUSED: Final[dict[str, Callable[[], bytes]]] = {
    "no-type": lambda: ordinary(kind=b""),
    "wrong-type": lambda: ordinary(kind=b"/Type/ObjStx"),
    "freed": lambda: hybrid(free=b"00000"),
}
_QUIET: Final = "--quiet"
_REFUSED: Final = [
    *((name, "extract", ()) for name in REFUSED),
    *((name, "extract", (_QUIET,)) for name in REFUSED),
    *((name, "rotate", (_QUIET,)) for name in REFUSED),
    *(("no-type", command, (_QUIET,)) for command in COMMANDS if command not in FIRST_TWO),
]


def _assert_refused(done: _Done) -> None:
    assert done.code == 1, done.message
    assert _DAMAGED in done.message  # `stamp` names the file first
    assert done.message.endswith(_ADVICE)
    assert done.files == {}  # nothing written, and the input is as it was


@pytest.mark.parametrize(("name", "command", "flags"), _REFUSED)
def test_ac11_a_file_that_would_lose_text_is_refused(
    run: _Run, name: str, command: str, flags: tuple[str, ...]
) -> None:
    data = REFUSED[name]()
    _assert_refused(run(data, COMMANDS[command][0], *flags))


_UNLOCK: Final = ["--password-file", "password", "--allow-decrypted-output"]


@pytest.mark.parametrize("command", ["extract", "rotate", "meta-set", "compress"])
def test_ac11_a_locked_file_is_refused_too(run: _Run, command: str) -> None:
    _assert_refused(run(locked_untyped(), [*COMMANDS[command][0], *_UNLOCK], _QUIET))


def test_ac11_a_batch_carries_on(run: _Run) -> None:
    arguments = ["rotate", "in.pdf", "good.pdf", "--pages", "1", "--angle", "90", "--out-dir", "o"]
    done = run(ordinary(kind=b""), arguments)
    assert [item["exit_code"] for item in done.payload["items"]] == [1, 0]
    assert list(done.files) == ["o/good.pdf"]


@pytest.mark.parametrize("name", ["no-type", "wrong-type"])
def test_ac11_the_advice_works(run: _Run, name: str) -> None:
    data = REFUSED[name]()
    repaired = run(data, ["repair", "in.pdf", *_OUT])
    _assert_texts(repaired, TEXTS)
    _assert_texts(run(repaired.files["out.pdf"], COMMANDS["extract"][0]), TEXTS[:1])


def _over_a_limit(text: str) -> tuple[str, str]:
    """How the message begins, and how it ends."""
    return f"the file's index is over a size limit of the PDF library ({text}", f"); {_ADVICE}"


@pytest.mark.parametrize("command", FIRST_TWO)
def test_ac11_a_limit_in_a_hybrid_files_other_table(run: _Run, command: str) -> None:
    """pypdf 6 went on without that table; pypdf 7 stops. The file can be valid (`B-649`)."""
    more = b"/DecodeParms<</Predictor 12/Columns 300000>>"
    done = run(hybrid(more=more), COMMANDS[command][0])
    assert (done.code, done.files) == (1, {})
    limit = "Number of columns 300000 exceeds "
    assert done.message.startswith("could not read PDF: " + _over_a_limit(limit)[0])
    assert done.message.endswith(_ADVICE)


@pytest.mark.parametrize(
    "key", [b"/Encrypt", b"/Encrypt<</Filter/Standard>>/ID"], ids=["encrypt", "id"]
)
def test_ac11_a_loop_in_a_hybrid_file_is_no_size_limit(run: _Run, key: bytes) -> None:
    """pypdf raises the error of a limit here too. Its text has a memory address."""
    for command in FIRST_TWO:
        done = run(looped_reference(key), COMMANDS[command][0])
        assert (done.code, done.files) == (1, {})
        assert done.message == (
            f"could not read PDF: the file is damaged and could not be opened; {_ADVICE}"
        )


def _opened(data: bytes) -> str:
    """What the checked reader says about *data*, or nothing."""
    try:
        pypdf_structure._reader_class()(io.BytesIO(data))
    except pypdf.errors.PdfReadError as error:
        return str(error)
    return ""


def test_ac11_the_limit_of_objects_in_a_search(monkeypatch: pytest.MonkeyPatch) -> None:
    """With a small limit, so that a small file will do. pypdf swallows the error in the first
    file, and hides it behind another one in the last."""
    asked: list[int] = []
    real = pypdf_structure._EntryLimit

    def small(value: int) -> int:
        asked.append(value)
        return real(5)

    searched = [prev(slip=-1), wrong_numbers(), no_older_table()]
    assert [_opened(data) for data in searched] == [""] * 3
    monkeypatch.setattr(pypdf_structure, "_EntryLimit", small)
    text = "".join(_over_a_limit("Maximum xref rebuild entry limit exceeded: 6 > 5."))
    assert [_opened(data) for data in searched] == [text] * 3
    monkeypatch.setattr(pypdf_structure, "_EntryLimit", int)
    with pytest.raises(pypdf.errors.LimitReachedError) as pypdfs_own:
        pypdf.PdfReader(io.BytesIO(wrong_numbers()), xref_rebuild_maximum_entries=5)
    assert "".join(_over_a_limit(str(pypdfs_own.value))) == text  # ours must be the same
    monkeypatch.setattr(pypdf_structure, "_EntryLimit", small)
    for data in (looped(), slipped(metadata(SOUND)), slipped(looped())):
        assert _opened(data) == ""  # pypdf does not search these files
    options = inspect.signature(pypdf.PdfReader).parameters
    assert set(asked) == {options["xref_rebuild_maximum_entries"].default}


@pytest.mark.parametrize("kind", [TypeError, KeyError, pypdf.errors.PdfStreamError])
def test_ac11_the_limit_of_objects_is_named_whatever_comes_after_it(
    monkeypatch: pytest.MonkeyPatch, kind: type[Exception]
) -> None:
    real = pypdf.PdfReader._rebuild_xref_table

    def rebuild(reader: Any, stream: Any) -> None:
        try:
            real(reader, stream)
        except pypdf.errors.LimitReachedError:
            raise kind("another error") from None

    limit = pypdf_structure._EntryLimit
    monkeypatch.setattr(pypdf_structure, "_EntryLimit", lambda _value: limit(5))
    monkeypatch.setattr(pypdf.PdfReader, "_rebuild_xref_table", rebuild)
    assert _opened(wrong_numbers()).startswith(_over_a_limit("Maximum xref rebuild entry ")[0])


@pytest.mark.parametrize(
    ("message", "make"),
    [
        ("Previous trailer cannot be read", lambda: prev(UNREADABLE)),
        ("XRef object at ", lambda: hybrid(UNREADABLE)),
    ],
)
def test_contract_pypdf_still_warns_in_these_words(
    caplog: pytest.LogCaptureFixture, message: str, make: Callable[[], bytes]
) -> None:
    """If this fails, `_OLDER_TABLE_UNREAD` needs pypdf's new text."""
    assert message in pypdf_structure._OLDER_TABLE_UNREAD
    with caplog.at_level(logging.WARNING, logger="pypdf._reader"):
        pypdf.PdfReader(io.BytesIO(make()))
    assert any(str(record.msg).startswith(message) for record in caplog.records)


_SWALLOWED: Final = """
import io, sys
import pypdf
from pdf_tooling.adapters.pypdf_structure import _OpeningReports
with _OpeningReports() as reports:
    pypdf.PdfReader(io.BytesIO(sys.stdin.buffer.read()))
print(bool(reports.pypdf_6_read_more))
"""


@pytest.mark.parametrize("make", [prev, hybrid])
def test_contract_a_refused_short_name_is_seen_in_an_older_table(
    make: Callable[[_Packing], bytes],
) -> None:
    """The second line of defence, if a later 7.2.x lacks the name that the product replaces.
    pypdf alone, in a process of its own: here the product may have changed it already."""
    for packing, seen in ((PACKINGS["Fl"], "True"), (UNREADABLE, "False")):
        done = subprocess.run(
            [sys.executable, "-c", _SWALLOWED], input=make(packing), capture_output=True, check=True
        )
        assert done.stdout.decode().strip() == seen


@pytest.mark.parametrize(
    ("error", "refused"),
    [
        (pypdf.errors.PdfReadError("Unexpected type '/X'"), False),  # as pypdf 6
        (NotImplementedError("Unsupported filter /X"), False),
        (pypdf.errors.PdfReadError("A reason that nobody has seen"), True),
        (pypdf.errors.LimitReachedError("Maximum of something new"), True),
        (pypdf.errors.DeprecationError("The filter name /X is deprecated"), True),
        (EOFError("neither pypdf's own nor on the list"), True),
    ],
    ids=["old-text", "old-class", "new-text", "new-limit", "short-name", "new-class"],
)
@pytest.mark.parametrize("make", [prev, hybrid])
@pytest.mark.parametrize("quiet", [False, True], ids=["", "quiet"])
def test_ac11_an_error_that_pypdf_6_did_not_have_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    quiet: bool,
    make: Callable[[], bytes],
    error: Exception,
    refused: bool,
) -> None:
    assert _opened(make()) == ""
    # `--quiet` sets the root logger like this. pypdf's warnings stop, the refusal must not.
    caplog.set_level(logging.ERROR if quiet else logging.WARNING)

    def fail(*_args: object, **_kwargs: object) -> bytes:
        raise error

    monkeypatch.setattr(pypdf.filters.FlateDecode, "decode", fail)
    text = f"an older part of the file's cross-reference table could not be read; {_ADVICE}"
    if isinstance(error, pypdf.errors.LimitReachedError):  # pypdf swallows it in `prev` only
        text = "".join(_over_a_limit(str(error)))
    assert _opened(make()) == (text if refused else "")


def test_ac11_the_level_of_pypdfs_logger_comes_back(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR, logger="pypdf._reader")
    assert _opened(prev()) == ""
    assert logging.getLogger("pypdf._reader").level == logging.ERROR


class _Weak(Exception):
    """An error that can tell whether something still holds it."""


@pytest.mark.parametrize("make", [prev, hybrid])
def test_ac11_a_swallowed_error_is_not_kept(
    monkeypatch: pytest.MonkeyPatch, make: Callable[[], bytes]
) -> None:
    """Its traceback holds the decoded table. A file can have thousands (CVE-2026-145060)."""
    seen: list[weakref.ref[_Weak]] = []

    def fail(*_args: object, **_kwargs: object) -> bytes:
        error = _Weak()
        seen.append(weakref.ref(error))
        raise error

    monkeypatch.setattr(pypdf.filters.FlateDecode, "decode", fail)
    with pypdf_structure._OpeningReports() as reports:
        reader = pypdf.PdfReader(io.BytesIO(make()))
    gc.collect()
    assert reports.pypdf_6_read_more
    assert reader.trailer
    assert [ref() for ref in seen] == [None]


#: Where the reading of an older table can end: pypdf's modules, and the functions that swallow.
_TABLE_MODULES: Final = [
    *("_reader", "_utils", "_codecs._codecs", "filters", "generic._base"),
    *("generic._data_structures", "generic._utils"),
]
_SWALLOWERS: Final = {"_read_xref_tables_and_trailers", "_read_xref"}
_KNOWN_ERRORS: Final = (
    234,
    "e6926c3a71adf454ecc6f52094bff7d70ca198b1a2a339ce4a54ad4ef24dbdc1",
)


def test_contract_pypdf_raises_no_new_error_in_an_older_table() -> None:
    """pypdf swallows any error in an older table, and the product must know which are new.

    If this fails, compare the new pypdf with 7.2.0 (`new_raises.py` in the evidence of PDF-190).
    An error that is new there must not begin like one of `_PASSED_OVER_TEXTS`. Then update this.
    """
    found = []
    for name in _TABLE_MODULES:
        path = importlib.import_module(f"pypdf.{name}").__file__
        assert path is not None
        source = Path(path).read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            called = isinstance(node, ast.Call) and "deprecat" in ast.unparse(node.func)
            swallows = isinstance(node, ast.FunctionDef) and node.name in _SWALLOWERS
            if isinstance(node, (ast.Raise, ast.Assert)) or called or swallows:
                text = ast.get_source_segment(source, node) or ""
                found.append(f"{name}: {' '.join(text.split())}")
    digest = hashlib.sha256("\n".join(sorted(found)).encode()).hexdigest()
    assert (len(found), digest) == _KNOWN_ERRORS


def test_contract_pypdf_still_reads_an_ignored_stream_as_null() -> None:
    """If this fails, pypdf refuses it itself and `PdfReader.get_object` no longer has to."""
    reader = pypdf.PdfReader(io.BytesIO(ordinary(kind=b"")))
    assert isinstance(reader.get_object(CONTENTS), pypdf.generic.NullObject)


# --------------------------------------------------------------------------- #
# AC12 -- what works must not be refused
# --------------------------------------------------------------------------- #

WORKS: Final[dict[str, Callable[[], bytes]]] = {
    "loop": looped,
    "slip": lambda: prev(slip=-1),
    "loop-and-slip": lambda: slipped(looped()),
    "no-filter-prev": lambda: unneeded(b"/Prev", NO_FILTER),  # these four are valid
    "no-filter-hybrid": lambda: unneeded(b"/XRefStm", NO_FILTER),
    "length-elsewhere-prev": lambda: unneeded(b"/Prev", LENGTH_ELSEWHERE),
    "length-elsewhere-hybrid": lambda: unneeded(b"/XRefStm", LENGTH_ELSEWHERE),
    "type-by-reference": lambda: ordinary(kind=b"/Type 14 0 R"),  # valid
    "freed-1": lambda: hybrid(free=b"00001"),
    "freed-65535": lambda: hybrid(free=b"65535"),
    "untyped-bookmark": lambda: ordinary(moved=11, kind=b""),  # nothing here needs it
    "other-generation": other_generation,
}


@pytest.mark.parametrize("name", WORKS)
@pytest.mark.parametrize("command", FIRST_TWO)
def test_ac12_a_file_that_loses_nothing_is_read(run: _Run, name: str, command: str) -> None:
    arguments, wanted = COMMANDS[command]
    done = run(WORKS[name](), arguments)
    _assert_texts(done, wanted)
    assert "ignoring" not in done.stderr


@pytest.mark.parametrize("make", [prev, hybrid])
def test_ac12_what_1_5_0_lost_too_is_not_refused(run: _Run, make: Callable[..., bytes]) -> None:
    """An old defect, kept as it is: 1.5.0 swallowed the same error and wrote the same page."""
    done = run(make(UNREADABLE), COMMANDS["extract"][0])
    assert done.code == 0, done.message
    assert _texts(done.files["out.pdf"]) == [""]


def test_ac12_a_report_that_does_not_need_the_object_still_works(run: _Run) -> None:
    for moved in (11, 12):
        done = run(ordinary(moved=moved, kind=b""), ["text", "in.pdf"])
        assert [page["text"] for page in done.payload["pages"]] == TEXTS


def test_ac12_every_user_file_is_opened_by_the_checked_reader() -> None:
    """pypdf's own ``PdfReader`` is only its parent, a type hint, or reads Tesseract's output."""
    found = []
    for path in Path(pypdf_structure.__file__).parents[1].rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        hints = {
            id(node)
            for block in ast.walk(tree)
            if isinstance(block, ast.If) and ast.unparse(block.test) == "TYPE_CHECKING"
            for node in ast.walk(block)
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "pypdf":
                named = "PdfReader" in {alias.name for alias in node.names}
            else:
                named = isinstance(node, ast.Attribute) and ast.unparse(node) == "pypdf.PdfReader"
            if named and id(node) not in hints:
                found.append(path.name)
    assert sorted(found) == ["pypdf_structure.py", "tesseract_ocr.py"]


# --------------------------------------------------------------------------- #
# AC13 -- disordered offsets (`B-631`): the typed error, not a traceback
# --------------------------------------------------------------------------- #


def test_ac13_old_metadata_is_counted(run: _Run) -> None:
    done = run(old_metadata(reverse=False), ["meta", "get", "in.pdf"])
    assert done.payload["residual_surfaces"]["unreferenced_metadata"] == 2


def _append(document: Any) -> None:
    require_composite().new_writer().append_pages(document, [1])


def _write(document: Any) -> None:
    writer = require_composite().new_writer()
    writer.append_pages(document, [1])
    writer.write(io.BytesIO())


def _outline(document: Any) -> None:
    document.top_level_outline()


#: ``function: (the object under disordered offsets, the call, one read inside the guard)``.
GUARDS: Final[dict[str, tuple[int, Callable[[Any], None], tuple[object, str]]]] = {
    "append_pages": (CONTENTS, _append, (pypdf.PdfWriter, "add_page")),
    "write": (12, _write, (pypdf_structure, "_donor_id_array")),
    "top_level_outline": (10, _outline, (pypdf.PdfReader, "outline")),
}


@pytest.mark.parametrize("function", GUARDS)
def test_ac13_disordered_offsets_end_in_the_typed_error(tmp_path: Path, function: str) -> None:
    moved, call, _ = GUARDS[function]
    source = tmp_path / "in.pdf"
    source.write_bytes(ordinary(moved=moved, reverse=True))
    with require_composite().open_document(source) as document:
        with pytest.raises(FailureError, match=r"^could not read PDF: Invalid offset") as caught:
            call(document)
    assert caught.value.path == str(source)
    frames = [entry.name for entry in caught.traceback if "pypdf_structure" in str(entry.path)]
    assert frames[-1] == function


class _NotPypdfs(Exception):
    """Stands for this product's own bug."""


@pytest.mark.parametrize("function", GUARDS)
def test_ac13_an_error_of_our_own_comes_out_raw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, function: str
) -> None:
    _, call, (owner, name) = GUARDS[function]
    source = tmp_path / "in.pdf"
    source.write_bytes(ordinary())

    def boom(*_args: object, **_kwargs: object) -> object:
        raise _NotPypdfs("planted")

    with require_composite().open_document(source) as document:
        monkeypatch.setattr(owner, name, property(boom) if name == "outline" else boom)
        with pytest.raises(_NotPypdfs, match="^planted$"):
            call(document)


@pytest.mark.parametrize("command", ["extract", "rotate", "merge"])
def test_ac13_the_commands(run: _Run, command: str) -> None:
    arguments = COMMANDS[command][0]
    moved = CONTENTS
    if command == "merge":
        arguments, moved = [*arguments, "--bookmarks", "preserve"], 10
    done = run(ordinary(moved=moved, reverse=True), arguments)
    assert (done.code, done.files) == (1, {})
    assert done.message.startswith("could not read PDF: Invalid offset ")


@pytest.mark.parametrize(
    ("make", "arguments"),
    [
        (old_metadata, ["meta", "get", "in.pdf"]),
        (lambda: ordinary(reverse=True), ["info", "in.pdf", "--pages-detail"]),
    ],
    ids=["meta-get", "info"],
)
def test_ac13_a_report_does_not_skip_what_it_cannot_read(
    run: _Run, make: Callable[[], bytes], arguments: list[str]
) -> None:
    """Without the error, `meta get` said that no old metadata is left, and `info` that a page
    has no text."""
    done = run(make(), arguments)
    assert done.code == 1
    assert done.message.startswith("could not read PDF: Invalid offset ")


# --------------------------------------------------------------------------- #
# AC14 -- `meta set` leaves an XMP packet it cannot write back (`B-646`)
# --------------------------------------------------------------------------- #

_META: Final = COMMANDS["meta-set"][0]


@pytest.mark.parametrize("separator", [b"\0", b" "], ids=["nul", "space"])
def test_ac14_meta_set_leaves_a_hex_packet_alone(run: _Run, separator: bytes) -> None:
    source = metadata((b"/ASCIIHexDecode", _hex(separator)))
    preview = run(source, _META, "--dry-run")
    done = run(source, _META)
    assert (preview.code, preview.files) == (0, {})
    assert "XMP packet left unchanged" in done.message
    assert done.payload["items"][0]["detail"]["wrote_xmp"] is False
    _assert_texts(done, TEXTS)
    output = io.BytesIO(done.files["out.pdf"])
    with pikepdf.open(io.BytesIO(source)) as old, pikepdf.open(output) as new:
        assert str(new.docinfo.Title) == "N"
        assert new.Root.Metadata.read_raw_bytes() == old.Root.Metadata.read_raw_bytes()
        assert new.Root.Metadata.Filter == old.Root.Metadata.Filter


def test_ac14_a_packet_that_must_be_written_back_fails(run: _Run) -> None:
    """With ``/EncryptMetadata false`` pypdf garbles the packet, so leaving it is no option."""
    # pikepdf would decode the packet, so the filter gets its real name after the encryption.
    plain = metadata((b"/ASCIIHexDecode", _hex(b" "))).replace(b"/Filter/ASCII", b"/Filtex/ASCII")
    source = locked(plain, R=4, metadata=False).replace(b"/Filtex", b"/Filter")
    arguments = [*_META, "--password-file", "password", "--allow-decrypted-output"]
    done = run(source, arguments)
    assert (done.code, done.files) == (1, {})
    assert done.message.startswith("could not read PDF: ")


@pytest.mark.parametrize("command", FIRST_TWO)
def test_a_process_of_its_own_gives_the_same(run: _Run, command: str) -> None:
    """The other tests share one process, so only its first command shows that the product changes
    pypdf in time."""
    arguments, wanted = COMMANDS[command]
    for data in (prev(PACKINGS["Fl"]), rebuilt(PACKINGS["tab"], older=True)):
        _assert_texts(run(data, arguments, alone=True), wanted)
    done = run(nested(600), arguments, _QUIET, alone=True)
    assert (done.code, done.files, done.message) == (1, {}, _TOO_DEEP)


# --------------------------------------------------------------------------- #
# AC15 -- a file over 75 MB without a usable index is read again (`B-630`)
# --------------------------------------------------------------------------- #

_PAD: Final = 75_000_001
LARGE: Final[dict[str, Callable[[int], bytes]]] = {
    "prev": lambda pad: prev(slip=-1, pad=pad),  # without the older table, the text was lost
    "prev-older": lambda pad: prev(slip=-1, pad=pad, older=True),  # an older text came back
    "wrong-numbers": lambda pad: wrong_numbers(pad=pad),  # valid for other readers, and refused
}


@pytest.mark.parametrize("name", LARGE)
def test_ac15_a_large_file_is_searched_again(run: _Run, name: str) -> None:
    arguments, wanted = COMMANDS["extract"]
    _assert_texts(run(LARGE[name](_PAD), arguments), wanted)


@pytest.mark.parametrize("command", COMMANDS)
def test_ac15_every_command_searches_a_large_file_again(run: _Run, command: str) -> None:
    """With small files and a lower limit, which is quicker."""
    arguments, wanted = COMMANDS[command]
    data = LARGE["prev-older"](LONG)
    _assert_texts(run(data, arguments, maximum_declared_stream_length=LONG), wanted)


#: What a stream of ``LONG`` bytes can say about its length. With "short", pypdf reads up to the
#: next object, and with nothing at all it looks for the end.
LENGTHS: Final[dict[str, bytes]] = {
    "right": b"/Length %d" % LONG,
    "too-large": b"/Length 88000000",
    "real": b"/Length %d.0" % LONG,
    "missing": b"",
    "short": b"/Length 1",
}


def _first_text(data: bytes) -> str:
    """The text of the first page, or the class of the error."""
    try:
        reader = pypdf_structure._reader_class()(io.BytesIO(data))
        return str(reader.pages[0].extract_text()).strip()
    except pypdf.errors.PyPdfError as error:
        return type(error).__name__


@pytest.mark.parametrize("length", [*LENGTHS, "of-the-file"])
def test_ac15_a_long_stream_is_refused_in_a_search(length: str) -> None:
    """The file may be longer than pypdf's limit for a stream, and a stream may not (CVE-2026-31826,
    CVE-2026-57204), whatever it says about its length.

    Also a contract: pypdf compares the length of the file as an ``int``, and one from the file as
    a number object of its own. If it no longer does, one of these tests fails.
    """
    data = long_stream(LENGTHS.get(length, b"/Length 0000"))
    if length == "of-the-file":
        data = data.replace(b"/Length 0000", b"/Length %04d" % len(data))
    if length != "too-large":
        assert _first_text(data) == TEXTS[0]
    with pypdf.apply_configuration(maximum_declared_stream_length=LONG - 1):
        assert _first_text(wrong_numbers(pad=LONG)) == TEXTS[0]  # longer than the limit as well
        assert _first_text(data) in ("LimitReachedError", "PdfReadError")


def test_ac15_only_the_length_of_a_file_passes_the_limit() -> None:
    limit, number = pypdf_structure._LengthLimit(10), pypdf.generic.NumberObject
    lengths: list[Any] = [10, 11, number(10), number(11), pypdf.generic.FloatObject(10.5)]
    assert [length > limit for length in lengths] == [False, False, False, True, True]
    assert [limit < length for length in lengths] == [False, False, False, True, True]


@pytest.mark.parametrize("error", [None, pypdf.errors.PdfReadError("planted"), OSError("planted")])
def test_ac15_the_length_limit_is_pypdfs_own_again(
    monkeypatch: pytest.MonkeyPatch, error: Exception | None
) -> None:
    seen: list[int] = []
    real = pypdf.PdfReader._rebuild_xref_table

    def rebuild(reader: Any, stream: Any) -> None:
        seen.append(pypdf.get_configuration().maximum_declared_stream_length)
        if error is not None:
            raise error
        real(reader, stream)

    monkeypatch.setattr(pypdf.PdfReader, "_rebuild_xref_table", rebuild)
    data = wrong_numbers()
    with pypdf.apply_configuration(maximum_declared_stream_length=1000):
        before = pypdf.get_configuration()
        if error is None:
            assert _opened(data) == ""
        else:
            with pytest.raises(type(error), match="^planted$"):
                pypdf_structure._reader_class()(io.BytesIO(data))
        assert pypdf.get_configuration() is before
    assert seen == [1000]  # never raised, only asked in another way


# --------------------------------------------------------------------------- #
# AC16 -- two faults in one table (`B-650`)
# --------------------------------------------------------------------------- #


def two_faults(name: bytes) -> bytes:
    """pypdf 6 could not decode the older table, which nothing needs, and never met its second
    fault. 7.2.0 decodes it, and the short name *name* too since the product reads that."""
    file = _File(BODIES)
    older = file.table_stream(30, (name, _hex(b"\0")), (), b"/Prev/X")
    return file.end(file.table([*BODIES], b"/Prev %d" % older))


@pytest.mark.parametrize("name", [b"/ASCIIHexDecode", b"/AHx"])
def test_ac16_a_wrong_type_in_the_table_is_a_typed_error(run: _Run, name: bytes) -> None:
    for command in FIRST_TWO:
        done = run(two_faults(name), COMMANDS[command][0], _QUIET)
        assert (done.code, done.files) == (1, {})
        assert done.message.startswith(
            "could not read PDF: the file is damaged and could not be opened ("
        )
        assert done.message.endswith("); " + _ADVICE)
    _assert_texts(run(two_faults(name), ["repair", "in.pdf", *_OUT]), TEXTS)


# --------------------------------------------------------------------------- #
# AC17 -- deep nesting: arrays in arrays, and pages that link to each other (`B-647`)
# --------------------------------------------------------------------------- #


def nested(levels: int, before: bytes = b"/Contents", inside: bytes = b"%s") -> bytes:
    """*levels* arrays in each other, in the first page's dictionary, before the key *before*.
    *inside* can put them into one more dictionary."""
    array = inside % (b"/X" + b"[" * levels + b"]" * levels)
    assert before in BODIES[3]
    file = _File({**BODIES, 3: BODIES[3].replace(before, array + before, 1)})
    return file.end(file.table([*BODIES]))


def linked(pages: int, action: bool) -> bytes:
    """Every page has a link to the next one, as a destination or as an action."""
    pdf = pikepdf.open(io.BytesIO(looped()))
    del pdf.pages[1], pdf.Root.Outlines
    while len(pdf.pages) < pages:
        pdf.add_blank_page()
    for page, target in zip(list(pdf.pages), list(pdf.pages)[1:], strict=False):
        place = pikepdf.Array([target.obj, pikepdf.Name.Fit])
        link = pikepdf.Dictionary(Subtype=pikepdf.Name.Link, Rect=[0, 0, 9, 9])
        if action:
            link.A = pikepdf.Dictionary(S=pikepdf.Name.GoTo, D=place)
        else:
            link.Dest = place
        page.obj.Annots = pikepdf.Array([link])
    buffer = io.BytesIO()
    pdf.save(buffer, object_stream_mode=pikepdf.ObjectStreamMode.generate)
    return buffer.getvalue()


# The next two are about where 1.5.0 stops as well. Without the raise in `main`, pypdf 7.2.0 stops
# before that.


@pytest.mark.parametrize(
    "make",
    [
        lambda: linked(139, action=False),
        lambda: nested(484),
        lambda: nested(484, before=b"/Type"),
    ],
    ids=["linked-destinations", "nested", "nested-first-key"],
)
def test_ac17_what_1_5_0_could_just_read_is_still_read(
    run: _Run, make: Callable[[], bytes]
) -> None:
    _assert_texts(run(make(), COMMANDS["extract"][0]), TEXTS[:1])


def test_ac17_as_many_linked_actions_as_1_5_0_could_copy(run: _Run) -> None:
    done = run(linked(108, action=True), COMMANDS["meta-set"][0])
    _assert_texts(done, TEXTS[:1] + [""] * 107)


_TOO_DEEP: Final = (
    "could not read PDF: arrays or dictionaries are nested too deeply to be read safely"
)


@pytest.mark.parametrize("flags", [(), (_QUIET,)], ids=["", "quiet"])
@pytest.mark.parametrize("before", [b"/Contents", b"/Type"])
@pytest.mark.parametrize("command", FIRST_TWO)
def test_ac17_half_a_page_is_refused(
    run: _Run, command: str, before: bytes, flags: tuple[str, ...]
) -> None:
    """Also a contract: it fails if pypdf renames the logger."""
    done = run(nested(600, before=before), COMMANDS[command][0], *flags)
    assert (done.code, done.files, done.message) == (1, {}, _TOO_DEEP)


def test_ac17_no_memory_is_no_half_page_either(monkeypatch: pytest.MonkeyPatch) -> None:
    """pypdf gives the same error if the memory runs out inside an array."""

    def fail(_stream: object) -> object:
        raise MemoryError

    monkeypatch.setattr(pypdf.generic.BooleanObject, "read_from_stream", staticmethod(fail))
    data = nested(1, inside=b"/Y[true]%s")
    reader = pypdf_structure._reader_class()(io.BytesIO(data))
    with pytest.raises(pypdf.errors.PdfReadError, match="^Error reading PDF file.$") as refused:
        reader.get_object(3)
    assert isinstance(refused.value.__cause__, MemoryError)


def test_ac17_lossy_compress_never_leaves_the_page_out(run: _Run) -> None:
    """Too many extra calls, and pypdf would read this. pikepdf stops at 500 levels, and then
    leaves the page out (`B-651`)."""
    done = run(nested(502), COMMANDS["compress"][0])
    assert (done.code, done.files, done.message) == (1, {}, _TOO_DEEP)


#: *n* levels, arrays and dictionaries mixed. 1.5.0 refused some of these, and lost text from
#: others.
MIXED: Final[dict[str, Callable[[int], bytes]]] = {
    "alternating": lambda n: b"[<</K" * (n // 2) + b"/Z" + b">>]" * (n // 2),
    "dictionaries": lambda n: b"<</K" * n + b"/Z" + b">>" * n,
    "one-in-the-middle": lambda n: b"[" * n + b"<</K" + b"[" * 200 + b"]" * 200 + b">>" + b"]" * n,
    "one-at-the-bottom": lambda n: b"[" * n + b"<</K/Z>>" + b"]" * n,
}


@pytest.mark.parametrize("shape", MIXED)
@pytest.mark.parametrize("levels", [498, 1000])
@pytest.mark.parametrize("before", [b"/Contents", b">>>>>>"], ids=["page", "resources"])
def test_ac17_mixed_nesting_is_refused(run: _Run, shape: str, levels: int, before: bytes) -> None:
    data = nested(0, before, b"/X" + MIXED[shape](levels) + b"%.0s")
    for command in FIRST_TWO:
        done = run(data, COMMANDS[command][0])
        assert (done.code, done.files, done.message) == (1, {}, _TOO_DEEP)


@pytest.mark.parametrize("older", [False, True])
def test_ac17_a_nested_older_table_is_refused(run: _Run, older: bool) -> None:
    """1.5.0 went on without this table, and lost the text or gave an older one."""
    for shape in MIXED.values():
        done = run(prev(older=older, more=b"/X" + shape(600)), COMMANDS["extract"][0])
        assert (done.code, done.files, done.message) == (1, {}, _TOO_DEEP)


@pytest.mark.parametrize("shape", MIXED)
def test_ac17_meta_get_names_the_nesting(run: _Run, shape: str) -> None:
    """A part of the report skips the error, and pypdf then takes the next look for a loop."""
    catalog = BODIES[1].replace(b"/Catalog", b"/Catalog/X" + MIXED[shape](1000))
    file = _File({**BODIES, 1: catalog})
    done = run(file.end(file.table(BODIES)), ["meta", "get", "in.pdf"])
    assert (done.code, done.message) == (1, _TOO_DEEP)


def test_contract_pypdf_still_keeps_half_a_dictionary() -> None:
    """If this fails, pypdf refuses it itself and `_NoHalfDictionary` is no longer needed."""
    script = """
import io, sys, pypdf
page = pypdf.PdfReader(io.BytesIO(sys.stdin.buffer.read())).get_object(3)
print("/Type" in page, "/Contents" in page)
"""
    done = subprocess.run(
        [sys.executable, "-c", script], input=nested(600), capture_output=True, check=True
    )
    assert done.stdout.split() == [b"True", b"False"]


def test_ac17_other_warnings_of_that_logger_look_as_before(run: _Run) -> None:
    data = nested(1, inside=b"/Rotate 0/Rotate 0%s")
    warning = "Multiple definitions in dictionary"
    assert warning in run(data, COMMANDS["extract"][0]).stderr
    assert warning not in run(data, COMMANDS["extract"][0], _QUIET).stderr


@pytest.mark.parametrize("before", [1000, 1234])
@pytest.mark.parametrize(
    ("error", "ends"),
    [(None, SystemExit), (FailureError("x"), SystemExit), (RecursionError(), RecursionError)],
    ids=["success", "typed", "recursion"],
)
def test_ac17_the_callers_limit_comes_back(
    monkeypatch: pytest.MonkeyPatch, error: Exception | None, ends: type[BaseException], before: int
) -> None:
    module = importlib.import_module("pdf_tooling.cli.main")
    during = []

    def app(**_kwargs: object) -> int:
        during.append(sys.getrecursionlimit())
        if error is not None:
            raise error
        return 0

    monkeypatch.setattr(module, "app", app)
    old = sys.getrecursionlimit()
    sys.setrecursionlimit(before)
    try:
        with pytest.raises(ends):
            module.main()
        assert (during, sys.getrecursionlimit()) == ([before + 20], before)
    finally:
        sys.setrecursionlimit(old)


# --------------------------------------------------------------------------- #
# AC18 -- an `/ID` that cannot be read (`B-655`)
# --------------------------------------------------------------------------- #

#: ``name: (the trailer's /ID, object 21, object 22)``.
_ONE: Final = b"21 0 R"
_ELEMENTS: Final = b"[21 0 R 21 0 R]"
UNREADABLE_IDS: Final[dict[str, tuple[bytes, bytes, bytes]]] = {
    "itself": (_ONE, b"21 0 R", b""),
    "a-pair": (_ONE, b"22 0 R", b"21 0 R"),
    "a-chain": (_ONE, b"22 0 R", b"[<41> <42>]"),
    "elements-itself": (_ELEMENTS, b"21 0 R", b""),
    "elements-a-chain": (_ELEMENTS, b"22 0 R", b"<41>"),
    "garbage": (_ONE, b"@@@ ]] >>", b""),
    "cut": (_ONE, b"[<41> (abc", b""),
    "bad-hex": (_ONE, b"[<4Z> <42>]", b""),
    "bad-stream": (_ONE, b"<</Length 99 0 R>>stream\nx", b""),
    "nested": (_ONE, b"[" * 700 + b"]" * 700, b""),
}


def _with_id(name: str) -> bytes:
    identifier, first, second = UNREADABLE_IDS[name]
    file = _File({**BODIES, 21: first, 22: second})
    return file.end(file.table([*BODIES, 21, 22], b"/ID " + identifier))


@pytest.mark.parametrize(
    ("name", "command"),
    [
        *((name, "extract") for name in UNREADABLE_IDS),
        *(("itself", command) for command in COMMANDS if command != "extract"),
    ],
)
def test_ac18_an_unreadable_id_does_not_stop_a_command(run: _Run, name: str, command: str) -> None:
    """Nothing in the pages depends on it, and 1.5.0 wrote these files."""
    arguments, wanted = COMMANDS[command]
    _assert_texts(run(_with_id(name), arguments), wanted)


# --------------------------------------------------------------------------- #
# AC19 -- `stamp --from` and resources that are lost (`B-657`)
# --------------------------------------------------------------------------- #

_FONTS: Final = b"/Resources<</Font<</F1 5 0 R>>>>"


def _with_resources(entry: bytes) -> bytes:
    """The first page has *entry* in place of its own ``/Resources``."""
    assert BODIES[3].count(_FONTS) == 1
    file = _File({**BODIES, 3: BODIES[3].replace(_FONTS, entry)})
    return file.end(file.table(BODIES))


def locked_and_searched() -> bytes:
    """The first page's resources are in an object stream of a locked file without a usable index.
    pypdf searches the file before it has the key, so it cannot read that stream (`B-653`)."""
    page = BODIES[3].replace(_FONTS, b"/Resources 15 0 R")
    file = _File({**BODIES, 3: page})
    file.pack({15: _FONTS.removeprefix(b"/Resources"), 21: b"null"})
    data = locked(file.end(file.table_stream(30)), "preserve")
    return data[: data.rindex(b"startxref")] + b"startxref\n7\n%%EOF\n"


LOST: Final[dict[str, Callable[[], bytes]]] = {
    "missing": lambda: _with_resources(b"/Resources 99 0 R"),
    "null": lambda: _with_resources(b"/Resources null"),
    "locked": locked_and_searched,
}
_STAMPED: Final = ["stamp", "in.pdf", "--from", "good.pdf"]
_LOST_TEXT: Final = "refers to resources that are missing or cannot be read"
#: ``role: (arguments, what the error names)``.
ROLES: Final[dict[str, tuple[list[str], str]]] = {
    "page": ([*_STAMPED, *_OUT], "page 1"),
    "in-place": ([*_STAMPED, "--in-place", "--no-backup"], "page 1"),
    "stamp": (COMMANDS["stamp-from"][0], "the page to be drawn"),
}


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("name", LOST)
def test_ac19_lost_resources_are_refused(run: _Run, name: str, role: str) -> None:
    """pypdf 6 ended in a traceback; pypdf 7 stamps the page, and its text or the stamp is gone."""
    arguments, what = ROLES[role]
    done = run(LOST[name](), [*arguments, *(_UNLOCK if name == "locked" else [])])
    assert (done.code, done.message) == (1, f"could not read PDF: {what} {_LOST_TEXT}")
    assert done.files == {}


@pytest.mark.parametrize("role", ["page", "stamp"])
@pytest.mark.parametrize("entry", [b"", b"/Resources<<>>"], ids=["absent", "empty"])
def test_ac19_no_resources_are_no_error(run: _Run, entry: bytes, role: str) -> None:
    done = run(_with_resources(entry), ROLES[role][0])
    assert done.code == 0, done.message
    pages = _texts(done.files["out.pdf"])
    assert [GOOD_TEXTS[0] in page for page in pages] == [True, role == "page"]


# --------------------------------------------------------------------------- #
# AC20 -- `meta set` and a value in `/Info` that pypdf cannot copy (`B-658`)
# --------------------------------------------------------------------------- #

_NOT_OPENED: Final = f"could not read PDF: the file is damaged and could not be opened; {_ADVICE}"
_LINKS: Final = {
    n: b"[%d 0 R]" % (n + 1) if n % 2 else b"<</A %d 0 R>>" % (n + 1) for n in range(21, 721)
}
#: ``name: (objects from 21 on, the error)``. The entry in `/Info` is object 21.
UNCOPIED: Final[dict[str, tuple[dict[int, bytes], str]]] = {
    "itself": ({21: b"21 0 R"}, _NOT_OPENED),
    "a-pair": ({21: b"22 0 R", 22: b"21 0 R"}, _NOT_OPENED),
    "a-chain": ({21: b"22 0 R", 22: b"(Old)"}, _NOT_OPENED),
    "a-long-list": (
        {21: b"[" + b"1 " * 100_001 + b"]"},
        "could not read PDF: Reached maximum array element count.",
    ),
    "a-deep-chain": ({**_LINKS, 721: b"(end)"}, _TOO_DEEP),
}
_SET: Final[dict[str, list[str]]] = {
    "title": ["--title", "N", *_OUT],
    "clear-producer": ["--clear-producer", *_OUT],
    "dry-run": ["--title", "N", *_OUT, "--dry-run"],
    "clear-all": ["--clear-all", *_OUT],
}


def _with_info(info: bytes, more: Mapping[int, bytes]) -> bytes:
    file = _File({**BODIES, 12: info, **more})
    return file.end(file.table([*BODIES, *more]))


@pytest.mark.parametrize("form", ["title", "dry-run"])
@pytest.mark.parametrize("name", UNCOPIED)
def test_ac20_an_entry_that_stays_and_cannot_be_copied_is_a_typed_error(
    run: _Run, name: str, form: str
) -> None:
    bodies, message = UNCOPIED[name]
    done = run(_with_info(b"<</Author 21 0 R>>", bodies), ["meta", "set", "in.pdf", *_SET[form]])
    assert (done.code, done.message) == (1, message)
    assert done.files == {}


@pytest.mark.parametrize("form", ["title", "clear-producer", "clear-all"])
@pytest.mark.parametrize("name", UNCOPIED)
def test_ac20_an_entry_that_goes_is_not_read(run: _Run, name: str, form: str) -> None:
    entry = b"/Producer" if form == "clear-producer" else b"/Title"
    source = _with_info(b"<<%s 21 0 R>>" % entry, UNCOPIED[name][0])
    done = run(source, ["meta", "set", "in.pdf", *_SET[form]])
    _assert_texts(done, TEXTS)
    with pikepdf.open(io.BytesIO(done.files["out.pdf"])) as output:
        info = output.trailer.Info
        assert {k: str(v) for k, v in info.items()} == ({"/Title": "N"} if form == "title" else {})


def test_ac20_the_advice_works(run: _Run) -> None:
    repaired = run(
        _with_info(b"<</Author 21 0 R>>", UNCOPIED["itself"][0]), ["repair", "in.pdf", *_OUT]
    )
    _assert_texts(repaired, TEXTS)
    _assert_texts(run(repaired.files["out.pdf"], COMMANDS["meta-set"][0]), TEXTS)


# --------------------------------------------------------------------------- #
# AC21 -- `meta set` edits only `/Info`, whatever else names the same object (`B-659`)
# --------------------------------------------------------------------------- #

#: What the trailer's `/Info` names, by object number.
SHARED: Final = {"catalogue": 1, "pages": 2, "page": 3, "bookmark": 11}


@pytest.mark.parametrize("locked", [False, True], ids=["open", "locked"])
@pytest.mark.parametrize("form", ["title", "clear-all", "in-place"])
@pytest.mark.parametrize("name", SHARED)
def test_ac21_an_object_that_info_shares_is_not_edited(
    run: _Run, name: str, form: str, locked: bool
) -> None:
    data = _with_info(b"<<>>", {}).replace(b"/Info 12 0 R", b"/Info %2d 0 R" % SHARED[name])
    if locked:
        buffer = io.BytesIO()
        with pikepdf.open(io.BytesIO(data)) as document:
            document.save(buffer, encryption=pikepdf.Encryption(user="u", owner="o"))
        data = buffer.getvalue()
    arguments = _SET.get(form, ["--clear-all", "--in-place", "--no-backup"])
    done = run(data, ["meta", "set", "in.pdf", *arguments, *(_UNLOCK if locked else [])])
    _assert_texts(done, TEXTS)
    (written,) = done.files.values()
    with pikepdf.open(io.BytesIO(written)) as output:
        with output.open_outline() as outline:
            assert [item.title for item in outline.root] == ["B"]
        info = output.trailer.Info
        assert info.objgen != output.Root.objgen
        assert info.get("/Title") == ("N" if form == "title" else None)


def test_ac21_an_indirect_entry_keeps_its_value(run: _Run) -> None:
    """1.5.0 wrote the source's object number, so the author was lost (`B-660`)."""
    source = _with_info(b"<</Title(T)/Author 21 0 R/Own 3 0 R>>", {21: b"(Writer)"})
    done = run(source, COMMANDS["meta-set"][0])
    _assert_texts(done, TEXTS)
    with pikepdf.open(io.BytesIO(done.files["out.pdf"])) as output:
        info = output.trailer.Info
        assert (str(info.Title), str(info.Author)) == ("N", "Writer")
        assert info.Own.objgen == output.pages[0].obj.objgen


@pytest.mark.parametrize(
    ("key", "form"),
    [(b"/Title", "title"), (b"/Producer", "clear-producer")],
    ids=["title", "clear-producer"],
)
@pytest.mark.parametrize("own", [{}, {21: b"<</Back 12 0 R>>"}], ids=["info", "a-pair"])
def test_ac21_a_way_back_to_info_does_not_keep_the_old_title(
    run: _Run, own: dict[int, bytes], key: bytes, form: str
) -> None:
    """A value that is replaced or cleared does not reach the output by the way back."""
    source = _with_info(b"<<%s(Old)/Author(W)/Own %d 0 R>>" % (key, 21 if own else 12), own)
    done = run(source, ["meta", "set", "in.pdf", *_SET[form]])
    _assert_texts(done, TEXTS)
    with pikepdf.open(io.BytesIO(done.files["out.pdf"])) as document:
        assert str(document.trailer.Info.Author) == "W"
        assert not [x for x in document.objects if b"(Old)" in x.unparse(resolved=True)]


def test_ac21_the_entries_keep_their_order(run: _Run) -> None:
    """A replaced entry keeps its place, and a cleared one is gone."""
    source = _with_info(b"<</Own 3 0 R/Title(T)/Producer(P)/Zed(z)/Subject(S)/Creator(C)>>", {})
    arguments = ["--subject", "X", "--title", "N", "--clear-producer", *_OUT]
    done = run(source, ["meta", "set", "in.pdf", *arguments])
    _assert_texts(done, TEXTS)
    info = pypdf.PdfReader(io.BytesIO(done.files["out.pdf"])).trailer["/Info"].get_object()
    assert isinstance(info, pypdf.generic.DictionaryObject)
    assert [str(key) for key in info] == ["/Own", "/Title", "/Zed", "/Subject", "/Creator"]
    assert [str(info[key]) for key in info if key != "/Own"] == ["N", "z", "X", "C"]


# --------------------------------------------------------------------------- #
# AC22 -- `stamp` and `watermark` change the content of the pages they are given only (`B-661`)
# --------------------------------------------------------------------------- #

_FORM: Final = _stream(
    b"BT /F1 24 Tf 72 700 Td (%s) Tj ET" % TEXTS[1].encode(),
    b"/Type/XObject/Subtype/Form/BBox[0 0 612 792]/Resources<</Font<</F1 5 0 R>>>>",
)
_DRAWS: Final = _page(b"22 0 R").replace(b"/Resources<<", b"/Resources<</XObject<</Fm 21 0 R>>")
#: ``name: (objects, the text of both pages)``. The first three are valid.
SHARED_CONTENT: Final[dict[str, tuple[dict[int, bytes], list[str]]]] = {
    "in-an-array": ({3: _page(b"[7 0 R 9 0 R]")}, [TEXTS[1], TEXTS[1]]),
    "in-an-array-turned": ({3: _page(b"9 0 R"), 4: _page(b"[7 0 R 9 0 R]")}, [TEXTS[1], TEXTS[1]]),
    "a-drawn-form": (
        {3: _page(b"21 0 R"), 4: _DRAWS, 21: _FORM, 22: _stream(b"/Fm Do", b"")},
        [TEXTS[1], TEXTS[1]],
    ),
    "names-a-page": ({4: _page(b"3 0 R")}, [TEXTS[0], ""]),
    "names-itself": ({4: _page(b"4 0 R")}, [TEXTS[0], ""]),
}
_WRITES: Final[dict[str, tuple[list[str], list[bool]]]] = {
    "stamp": ([*_STAMPED, *_OUT], [True, True]),
    "stamp-1": ([*_STAMPED, "--pages", "1", *_OUT], [True, False]),
    "stamp-2": ([*_STAMPED, "--pages", "2", "--in-place", "--no-backup"], [False, True]),
    "watermark": (["watermark", "in.pdf", "--text", GOOD_TEXTS[0], *_OUT], [True, True]),
}


@pytest.mark.parametrize("form", _WRITES)
@pytest.mark.parametrize("name", SHARED_CONTENT)
def test_ac22_only_the_chosen_pages_change(run: _Run, name: str, form: str) -> None:
    bodies, wanted = SHARED_CONTENT[name]
    file = _File({**BODIES, **bodies})
    arguments, marked = _WRITES[form]
    done = run(file.end(file.table({**BODIES, **bodies})), arguments)
    _assert_texts(done, wanted)
    (written,) = done.files.values()
    assert [page.count(GOOD_TEXTS[0]) for page in _texts(written)] == [int(m) for m in marked]
