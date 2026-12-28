"""``StructureEngine`` primary adapter — pypdf.

pypdf is the default structure backend: pure Python, BSD-3-Clause, and the one
that reads a document's shape without pulling a C library into the process.
``pikepdf_structure`` is the capability-selected secondary for the things qpdf
does better (repair, linearization, object streams, robust encryption).

Every pypdf import in this file is **function-local**, so importing this module
costs nothing and ``doctor`` can load all eight adapters inside the startup
budget. That is a rule, not an optimisation: ``PLAN.md`` §12 R-13 is asserted by
a test that fails if importing ``cli.main`` leaves an engine in ``sys.modules``.

**PDF-12.** This adapter never performs `compress`/`repair`/`linearize` --
those are pikepdf's `"object-streams"`/`"repair"`/`"linearize"` capabilities
-- so the three methods below are **explicit refusals** (exit 3, naming
pikepdf), never a silent fallback (`PLAN.md` §5.5). What this adapter DOES
own is the `--images downsample|recompress` pre-pass, over its own
`"image-pass"` capability: Pillow resamples in-scope images and
`page.images[i].replace(...)` re-embeds them, exactly the §7.1 mechanism the
plan names for `compress`.
"""

from __future__ import annotations

import contextlib
import functools
import inspect
import io
import logging
import re
import sys
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, BinaryIO, Final

from pdf_tooling.adapters import AdapterProbe, package_probe
from pdf_tooling.errors import AuthError, EngineMissingError, FailureError, NoInputError, UsageError
from pdf_tooling.models import DocumentInfo, PageInfo
from pdf_tooling.output.logging import get_logger
from pdf_tooling.ports import BROKEN_INSTALL_HINT
from pdf_tooling.ports.raster import PIXEL_BUDGET
from pdf_tooling.ports.structure import (
    PASSWORD_HINT,
    CompositeOutcome,
    CompressOutcome,
    ImagePassOutcome,
    MetadataFacts,
    MetadataWriteOutcome,
    RepairOutcome,
    algorithm_name,
)
from pdf_tooling.safety.paths import source_read_error
from pdf_tooling.secret import Secret

if TYPE_CHECKING:  # pragma: no cover - typing only, never imported at runtime
    from pypdf import PageObject, PdfReader
    from pypdf._page import ImageFile

__all__ = ["ADAPTER", "PypdfOpenDocument", "PypdfStructureAdapter", "PypdfStructureWriter"]

_NAME: Final[str] = "pypdf"
_DISTRIBUTION: Final[str] = "pypdf"
_MODULE: Final[str] = "pypdf"

#: The pypdf writer method that serialises the body for `_content_checksum`.
#: A private, read with no default: a rename raises at the first write.
_STRUCTURE_WRITER: Final[str] = "_write_pdf_structure"

#: What this adapter claims it can do. ``ports.require(..., capability=...)``
#: selects on these tokens, so they are a contract between adapters and the
#: registry rather than documentation.
#: `"image-pass"` (PDF-12) is `compress --images downsample|recompress`'s own
#: capability -- pypdf/Pillow work, never pikepdf's.
#: `"composite"` (PDF-14) is `watermark`/`stamp`'s own capability -- declared
#: ONLY by this adapter so it disambiguates against the pikepdf secondary
#: (X-76: selected by capability, never by adapter name; `require_composite()`
#: mirrors the landed `require_image_pass()`).
_CAPABILITIES: Final[frozenset[str]] = frozenset(
    {"read", "metadata", "pages", "image-pass", "composite"}
)

#: PDF-12's optimize operations this adapter explicitly refuses. Named once so
#: the three refusal methods below stay identical in shape.
_OPTIMIZE_HINT: Final[str] = (
    f"install pikepdf. Install it with: {BROKEN_INSTALL_HINT}. "
    "Run 'pdftooling doctor' to see which engines resolved."
)

#: [B-078 / B-086] The hint now lives at the port
#: (``ports.structure.PASSWORD_HINT``), not here. **Moved by PDF-20**, which
#: also dropped its `--password-file` clause: no verb that can reach this
#: message declares that flag, so the instruction named a flag its own reader
#: would be refused for using. The comment this replaces argued the copy was
#: deliberate -- *"duplicated here rather than imported so this adapter never
#: reaches into its sibling's module for a private symbol"* -- and it was right
#: about the fix it refused. Importing from the PORT is not reaching into a
#: sibling adapter; both adapters already import from it, and `PDF-13` moved
#: `ENCRYPTION_ALGORITHMS` out of this very file for the same reason.

#: Filters that mean "converting this to JPEG would lose information" --
#: skipped, counted, and the count is reported (D-12.2's skip rule).
_UNENCODABLE_FILTERS: Final[frozenset[str]] = frozenset({"/CCITTFaxDecode", "/JBIG2Decode"})

#: Filters whose data pypdf hands to Pillow as a complete image file. Pillow
#: refuses more than ``PIXEL_BUDGET`` pixels there; every other image is raw
#: samples, which only pypdf's own limit bounds.
_PILLOW_FILTERS: Final[frozenset[str]] = _UNENCODABLE_FILTERS | {"/DCTDecode", "/JPXDecode"}

#: The most memory pypdf may count for one image it reads or writes in the
#: image pass: Pillow's pixel ceiling at pypdf's 4 bytes per pixel. pypdf's
#: default (75,000,000) refuses colour images over 18.75 megapixels.
_IMAGE_BUFFER_LIMIT: Final[int] = 4 * PIXEL_BUDGET

#: Samples per pixel as pypdf reads raw data: by device colour space, or else by the
#: number of components, which pypdf uses as an index into its list of image modes.
_DEVICE_SAMPLES: Final[Mapping[str, int]] = {"/DeviceGray": 1, "/DeviceRGB": 3, "/DeviceCMYK": 4}
_COUNTED_SAMPLES: Final[Mapping[float, int]] = {0: 1, 1: 1, 2: 1, 3: 3, 4: 4, 5: 1, 6: 1}
_COLOR_SPACE_ITEMS: Final[Mapping[str, int]] = {"/ICCBased": 2, "/Separation": 3, "/DeviceN": 3}
#: pypdf refuses a colour space nested deeper than this.
_COLOR_SPACE_DEPTH: Final[int] = 11

#: The ONE encryption-algorithm map now lives at the port
#: (``ports.structure.ENCRYPTION_ALGORITHMS``), not here. **Moved by PDF-13**
#: for the reason this comment already gave when the map was local: *"a second
#: copy is how two verbs start disagreeing about what a file is encrypted
#: with."* PDF-13's `permissions` answers from the pikepdf adapter while
#: ``info`` answers from this one, so the map had to become shared or become
#: duplicated. The rows are unchanged; only their home moved.

#: Permission bits, ISO 32000-1 Table 22, 1-based bit numbers. Spelled as raw
#: bit positions rather than as an engine enum so the decoding is a property of
#: the *format* and survives an engine swap. Reserved bits (7, 8, 13-32) are
#: deliberately absent: they are set to 1 in every conforming file and reporting
#: them would bury the four tokens a user came for in twenty-six that mean
#: nothing.
_PERMISSION_BITS: Final[tuple[tuple[str, int], ...]] = (
    ("print", 3),
    ("modify", 4),
    ("copy", 5),
    ("annotate", 6),
    ("fill-forms", 9),
    ("extract-accessibility", 10),
    ("assemble", 11),
    ("print-high-resolution", 12),
)


def _decode_permissions(bits: int | None) -> tuple[str, ...]:
    """Decode the ``/P`` bitmask into stable tokens. Empty tuple when unknown."""
    if bits is None:
        return ()
    return tuple(name for name, bit in _PERMISSION_BITS if bits & (1 << (bit - 1)))


def _algorithm(encryption: Any) -> tuple[str | None, str | None]:
    """``(algorithm, warning)`` from an encryption dictionary.

    Returns ``(None, warning)`` rather than a plausible-looking guess when the
    dictionary does not match a known combination, because an encryption
    algorithm reported wrongly is worse than one reported as unknown.
    """
    if encryption is None:
        return None, None
    version = int(encryption.get("/V", 0) or 0)
    length = int(encryption.get("/Length", 40) or 40)
    method = ""
    crypt_filters = encryption.get("/CF")
    if crypt_filters is not None:
        default = encryption.get("/StmF", "/StdCF")
        entry = crypt_filters.get_object().get(str(default))
        if entry is not None:
            method = str(entry.get_object().get("/CFM", "") or "")
    algorithm = algorithm_name(version, method, length)
    if algorithm is not None:
        return algorithm, None
    return None, (
        f"unrecognised encryption dictionary (/V {version}, /CFM {method or 'none'}, "
        f"/Length {length}); reporting the algorithm as null rather than guessing"
    )


def _pdf_version(header: str) -> str:
    """``"%PDF-1.7"`` -> ``"1.7"``. Anything unexpected is passed through as-is."""
    text = header.strip()
    prefix = "%PDF-"
    return text[len(prefix) :] if text.startswith(prefix) else text


def _page_info(number: int, page: Any, path: str) -> PageInfo:
    from pypdf.generic import is_null_or_none

    box = page.mediabox
    resources = page.get("/Resources")
    images = 0
    if resources is not None:
        xobjects = resources.get_object().get("/XObject")
        if is_null_or_none(xobjects):  # an empty list, unless other readers see one there
            _refuse_lost_lists(page, f"page {number}", ("/XObject",), path)
        else:
            images = sum(
                1
                for entry in xobjects.get_object().values()
                if str(entry.get_object().get("/Subtype", "")) == "/Image"
            )
    try:
        text = page.extract_text() or ""
    # A page that will not yield text is not a malformed document.
    except Exception:
        text = ""
    rotation = int(page.get("/Rotate", 0) or 0) % 360
    return PageInfo(
        number=number,
        width_pt=float(box.width),
        height_pt=float(box.height),
        rotation=rotation,
        has_text=bool(text.strip()),
        image_count=images,
    )


#: What pypdf warns when it opens a file but could not read an older part of the cross-reference
#: table. pypdf 6 did so too, on valid files as well, so the warning alone refuses nothing.
#: The texts here are not a public contract: tests drive them on files.
_OLDER_TABLE_UNREAD: Final[tuple[str, ...]] = ("Previous trailer cannot be read", "XRef object at ")
#: The errors that pypdf 6 passed over there as well: Python's own, and pypdf's by how their text
#: begins. Any other error, such as `DeprecationError`, is new or unknown, and the file is refused.
_PASSED_OVER_CLASSES: Final[tuple[type[Exception], ...]] = (
    *(ArithmeticError, AssertionError, AttributeError, LookupError),
    *(NotImplementedError, OSError, RecursionError, TypeError, ValueError),
)
_PASSED_OVER_TEXTS: Final[tuple[str, ...]] = (
    # The table itself
    *("Unexpected type ", "Size missing from XRef stream ", "Too many entry sizes: "),
    *("Unknown xref type: ", "Invalid size in convert_to_int"),
    "Maximum XRef stream entry limit reached: ",
    # Its dictionary, and where its data starts and ends
    *("Could not read ", "Dictionary read error ", "Error reading ", "Expecting a NameObject "),
    *("File ended unexpectedly.", "Generation number exceeds ", "Illegal character in NameObject "),
    *("Invalid Elementary Object ", "Invalid hexadecimal character ", "Name read error"),
    *("Invalid indirect object reference ", "Object ID exceeds ", "Stream has ended unexpectedly"),
    *(
        "Stream data must be followed by ",
        "Stream length not defined",
        "Unable to find 'endstream'",
    ),
    *("Declared stream length of ", "Maximum number of leading comments ", "Reached maximum "),
    *("Read stream length of ", "Requested length of ", "Token exceeds maximum length "),
    # Its filters
    *(
        "Color value ",
        "Expected boolean for ",
        "Expected integer for ",
        "Expected positive number ",
    ),
    *("Expected valid 32 bit unsigned value ", "LZW code ", "Limit reached while decompressing"),
    *("Maximum filter count ", "Memory limit reached while ", "More than 16 bits per component "),
    *(
        "Number of columns ",
        "Recovery limit reached ",
        "Row length of ",
        "Stream decoding exceeded ",
    ),
    *("Unable to decode JBIG2 data.", "Unsupported PNG filter ", "Unsupported flatedecode "),
    *("brotli is required ", "jbig2dec"),
)
_HEX_SPACES: Final[bytes] = b"\0\t\n\x0b\f\r "  # as in pypdf 7.2.0, and the vertical tab
_HEX_PIECE: Final[int] = 1 << 20
#: How two of pypdf's errors begin. pypdf 6 did not raise the first.
_DISORDERED: Final[str] = "Invalid offset "
_LOOP: Final[str] = "Detected loop "
_TOO_DEEP: Final[str] = "arrays or dictionaries are nested too deeply to be read safely"
_REPAIR_FIRST: Final[str] = "run `repair` on it first, then check that its output is complete"
_OLDER_PART: Final[str] = (
    f"an older part of the file's cross-reference table could not be read; {_REPAIR_FIRST}"
)
_LOST_RESOURCES: Final[str] = "refers to resources that are missing or cannot be read"
#: The lists of names that `merge_page` puts together. `/ProcSet` holds nothing that is drawn.
_LISTS: Final = (
    "/ExtGState",
    "/ColorSpace",
    "/Pattern",
    "/Shading",
    "/XObject",
    "/Font",
    "/Properties",
)
_NOT_OPENED: Final[str] = f"the file is damaged and could not be opened{{}}; {_REPAIR_FIRST}"


class _OpeningReports(logging.Filter):
    """Collects what pypdf warns while it opens a file. A filter on pypdf's own logger, not a
    handler: under ``--quiet`` no warning would reach a handler. What the user sees stays."""

    def __enter__(self) -> _OpeningReports:
        #: Why the file is refused, or nothing. Mostly because pypdf 6 read more. The text only:
        #: the traceback of a kept error would keep every decoded table in memory.
        self.pypdf_6_read_more = ""
        self._logger = logging.getLogger("pypdf._reader")
        self._shown = self._logger.isEnabledFor(logging.WARNING)
        self._level = self._logger.level
        self._logger.setLevel(logging.WARNING)
        self._logger.addFilter(self)
        return self

    def __exit__(self, *_exc: object) -> None:
        self._logger.removeFilter(self)
        self._logger.setLevel(self._level)

    def filter(self, record: logging.LogRecord) -> bool:
        text = str(record.msg)
        # pypdf warns inside its `except`, so the error it passes over is still at hand.
        error = sys.exc_info()[1]
        if text.startswith(_OLDER_TABLE_UNREAD) and not _passed_over_by_pypdf_6(error):
            over = type(error).__name__ == "LimitReachedError"
            self.pypdf_6_read_more = _over_a_limit(str(error)) if over else _OLDER_PART
            if str(error) == _TOO_DEEP:  # pypdf 6 went on without the table, and so does `repair`
                self.pypdf_6_read_more = _TOO_DEEP
        return self._shown


def _passed_over_by_pypdf_6(error: BaseException | None) -> bool:
    if type(error).__module__ == "pypdf.errors":
        return str(error).startswith(_PASSED_OVER_TEXTS)
    return isinstance(error, _PASSED_OVER_CLASSES)


class _EntryLimit(int):
    """pypdf's limit of objects in a rebuild, unchanged. It notes when it stopped one, because
    pypdf swallows that error. (Python asks a subclass of ``int`` first in ``count > limit``.)"""

    #: What pypdf says then, or nothing.
    reached = ""

    def __lt__(self, count: int) -> bool:
        over = int(self) < count
        if over:
            self.reached = f"Maximum xref rebuild entry limit exceeded: {count} > {int(self)}."
        return over


class _LengthLimit(int):
    """pypdf's limit for the length of a stream, unchanged. 7.2.0 holds a file that it must search
    to the same limit, and pypdf 6 did not. That length is a plain ``int``, and this lets it pass.
    A length that comes from the file is a number object of pypdf, and is held to the limit
    (CVE-2026-31826, CVE-2026-57204). What pypdf has to read to find a stream's end is too: it
    asks ``>=`` there."""

    def __lt__(self, length: float) -> bool:
        return type(length) is not int and int(self) < length


def _over_a_limit(reason: str) -> str:
    """Such a file can be valid, so this does not call it damaged."""
    return f"the file's index is over a size limit of the PDF library ({reason}); {_REPAIR_FIRST}"


class _NoHalfDictionary(logging.Filter):
    """pypdf keeps half of a dictionary if something in it is nested too deeply, and only warns.
    pypdf 6 refused some of these files and lost text from others. This refuses them all, valid
    ones included: nothing says which half is missing. The limit is about 490 levels, and it
    depends on the command and on Python. (PDF-190)

    The name of pypdf's logger is no public contract: a test drives a file. Wrapping its functions
    instead would cost a level of calls for each nested array. A program that imports this module
    and turns logging off (``logging.disable``) turns this off too. The command cannot be started
    that way, and ``--quiet`` does not do it.
    """

    def __init__(self, logger: logging.Logger) -> None:
        super().__init__()
        self._logger = logger

    def filter(self, record: logging.LogRecord) -> bool:
        from pypdf.errors import PdfReadError

        error = sys.exc_info()[1]
        if error is not None and isinstance(error.__cause__, RecursionError):
            # Each dictionary further out looks at the cause again, so that must stay the same.
            raise PdfReadError(_TOO_DEEP) from error.__cause__
        if error is not None and isinstance(error.__cause__, MemoryError):
            raise error
        above = self._logger.parent  # `--quiet` sets its level there
        return above is None or above.isEnabledFor(record.levelno)


def _read_what_pypdf_6_read() -> None:
    """Undo two changes of pypdf 7.0: it refuses a filter's short name, such as ``/Fl``, and a
    vertical tab in hex data. It still decodes both once asked to. No size limit changes.

    If a later 7.2.x lacks the private name, the first part does nothing; a test then fails.
    """
    from pypdf import filters

    vars(filters)["_deprecate_inline_image_filters"] = lambda *_args, **_kwargs: None
    decode = filters.ASCIIHexDecode.decode

    def decode_with_tabs(data: str | bytes, *args: Any, **kwargs: Any) -> bytes:
        raw = data.encode() if isinstance(data, str) else data
        if b"\x0b" not in raw:
            return decode(raw, *args, **kwargs)
        # In pieces: one more copy of the data would take more memory than pypdf does alone.
        end = raw.find(b">") if b">" in raw else len(raw)
        digits, parts = b"", []
        for start in range(0, end, _HEX_PIECE):
            digits += raw[start : min(start + _HEX_PIECE, end)].translate(None, _HEX_SPACES)
            even = len(digits) & ~1
            parts.append(decode(digits[:even] + b">", *args, **kwargs))
            digits = digits[even:]
        parts.append(decode(digits + raw[end : end + 1], *args, **kwargs))
        return b"".join(parts)

    vars(filters)["ASCIIHexDecode"].decode = staticmethod(decode_with_tabs)


@functools.cache
def _reader_class() -> type[PdfReader]:
    """The one way this file opens a PDF: pypdf's ``PdfReader``, made safe (PDF-190).

    pypdf 7.2.0 still opens some damaged files whose objects it can no longer read, and says so
    in a warning or not at all. A command would then write a PDF without their text and exit 0.
    This class reads what 1.5.0 read, and refuses the file where 1.5.0 kept text that would now
    be lost. What 1.5.0 lost as well stays as it was, except in files that are nested too deeply.
    The error is pypdf's own ``PdfReadError``, so that a caller needs no guard of a second class.
    """
    from pypdf import PdfReader, apply_configuration, get_configuration
    from pypdf.errors import LimitReachedError, PdfReadError, PyPdfError
    from pypdf.generic import IndirectObject, NameObject, NullObject, StreamObject

    _read_what_pypdf_6_read()
    parser = logging.getLogger("pypdf.generic._data_structures")
    parser.setLevel(logging.WARNING)
    parser.addFilter(_NoHalfDictionary(parser))
    options = inspect.signature(PdfReader).parameters
    entry_limit = int(options["xref_rebuild_maximum_entries"].default)
    can_be_raised: tuple[type[Exception], ...] = (PyPdfError, *_PASSED_OVER_CLASSES)

    class CheckedReader(PdfReader):
        #: Set when an object stream could not be read, or an object is nested too deeply. A report
        #: may have swallowed the error.
        disordered: PdfReadError | None = None
        #: Set while pages are copied (PDF-192): what to read in place of an object.
        as_copied: Callable[[int, Any], Any] | None = None

        def __init__(self, stream: str | Path | IO[bytes]) -> None:
            entries = _EntryLimit(entry_limit)
            length = _LengthLimit(get_configuration().maximum_declared_stream_length)
            try:
                with (
                    _OpeningReports() as reports,
                    apply_configuration(maximum_declared_stream_length=length),
                ):
                    super().__init__(stream, xref_rebuild_maximum_entries=entries)
            except can_be_raised as error:
                if entries.reached:  # pypdf went on, and then found no table that it can use
                    raise PdfReadError(_over_a_limit(entries.reached)) from error
                hybrid = "/XRefStm" in getattr(self, "trailer", ())
                if isinstance(error, LimitReachedError) and hybrid:
                    # pypdf 6 went on without the table that `/XRefStm` names (CVE-2026-145085).
                    # Its other limits ended in this error too, and stay with `B-625`.
                    if str(error).startswith(_LOOP):  # no size limit; the text has an address
                        raise PdfReadError(_NOT_OPENED.format("")) from error
                    raise PdfReadError(_over_a_limit(str(error))) from error
                if isinstance(error, TypeError):
                    # Two faults in one table: pypdf 7.2.0 reads hex data with NUL bytes, which
                    # pypdf 6 did not, and then meets a value of the wrong type (`B-650`).
                    raise PdfReadError(_NOT_OPENED.format(f" ({error})")) from error
                raise
            if entries.reached:  # pypdf went on, without the older table
                raise PdfReadError(_over_a_limit(entries.reached))
            if reports.pypdf_6_read_more:
                raise PdfReadError(reports.pypdf_6_read_more)

        def get_object(self, indirect_reference: Any) -> Any:
            """pypdf 7.2.0 reads an object as null if its object stream is missing or does not
            say ``/Type /ObjStm``. 1.5.0 failed there, and so does this."""
            try:
                found: Any = super().get_object(indirect_reference)
            except PdfReadError as error:
                if str(error).startswith((_DISORDERED, _TOO_DEEP)):
                    self.disordered = error
                raise
            if isinstance(found, StreamObject):
                kind = found.get("/Type")
                if isinstance(kind, IndirectObject):
                    # Valid, but pypdf 7.2.0 does not follow this reference. Null meanwhile, in
                    # case the name is in this same stream.
                    found[NameObject("/Type")] = NullObject()
                    name: Any = super().get_object(kind)
                    found[NameObject("/Type")] = name if name == "/ObjStm" else kind
            elif isinstance(found, NullObject):
                number = getattr(indirect_reference, "idnum", indirect_reference)
                compressed = getattr(indirect_reference, "generation", 0) == 0
                if compressed and number in self.xref_objStm:
                    holder: Any = super().get_object(self.xref_objStm[number][0])
                    if not isinstance(holder, StreamObject) or holder.get("/Type") != "/ObjStm":
                        raise PdfReadError(
                            f"the file is damaged, and object {number} could not be read; "
                            + _REPAIR_FIRST
                        )
            if self.as_copied is None:
                return found
            return self.as_copied(getattr(indirect_reference, "idnum", indirect_reference), found)

        @functools.cached_property
        def page_objects(self) -> frozenset[int]:
            """The object numbers of the pages in the page tree.

            In a damaged file, the tree can name a font, or the content of a page. That is no page.
            """
            return frozenset(
                page.indirect_reference.idnum
                for page in self.pages
                if page.indirect_reference is not None
                and (
                    _resolved(page, "/Type") == "/Page" or "/Parent" in page or "/Contents" in page
                )
            )

        @functools.cached_property
        def listed_notes(self) -> tuple[frozenset[int], frozenset[int]] | None:
            """The object numbers in the ``/Annots`` of all pages, and in ``/Popup`` of these notes.

            None if a list cannot be read.
            """
            listed: set[int] = set()
            popups: set[int] = set()
            try:
                for page in self.pages:
                    if "/Annots" in page:
                        numbers, notes = _listed([page.raw_get("/Annots")])
                        listed |= numbers
                        found = [note.raw_get("/Popup") for note in notes if "/Popup" in note]
                        popups |= {each.idnum for each in found if hasattr(each, "idnum")}
            except Exception:  # damaged: whoever copies this page gets the error
                return None
            return frozenset(listed), frozenset(popups)

    return CheckedReader


def _refuse_a_wrong_report(reader: PdfReader) -> None:
    """Some helpers of a report skip what they cannot read. pypdf 6 could read a stream with
    disordered offsets, so there a skipped object would make the report wrong, not shorter. An
    object that is nested too deeply is not skipped either."""
    error = getattr(reader, "disordered", None)
    if error is not None:
        raise error


def _fonts(reader: PdfReader) -> tuple[str, ...]:
    """``/BaseFont`` names across every page, deduped and sorted.

    Names only. No embedding, subsetting or substitutability analysis is
    performed, and none is implied by the field's presence.
    """
    names: set[str] = set()
    for page in reader.pages:
        resources = page.get("/Resources")
        if resources is None:
            continue
        fonts = resources.get_object().get("/Font")
        if fonts is None:
            continue
        for entry in fonts.get_object().values():
            base = entry.get_object().get("/BaseFont")
            if base is not None:
                names.add(str(base).lstrip("/"))
    return tuple(sorted(names))


def _metadata(reader: PdfReader) -> dict[str, str]:
    raw = reader.metadata
    if raw is None:
        return {}
    return {str(key): str(value) for key, value in raw.items() if value is not None}


# --------------------------------------------------------------------------- #
# PDF-14 -- `meta get`/`meta set`'s D2.1 alignment table, and the read/write
# helpers built on it. ONE table, read by both directions, so a report field
# and its write can never disagree about which `/Info` key or which XMP
# property it means.
# --------------------------------------------------------------------------- #

#: ``(report field, /Info key without the slash, XmpInformation attribute)``.
_ALIGNMENT: Final[tuple[tuple[str, str, str], ...]] = (
    ("title", "Title", "dc_title"),
    ("author", "Author", "dc_creator"),
    ("subject", "Subject", "dc_description"),
    ("keywords", "Keywords", "pdf_keywords"),
    ("creator", "Creator", "xmp_creator_tool"),
    ("producer", "Producer", "pdf_producer"),
    ("creation_date", "CreationDate", "xmp_create_date"),
    ("mod_date", "ModDate", "xmp_modify_date"),
)


def _alignment_row(field: str) -> tuple[str, str, str]:
    for row in _ALIGNMENT:
        if row[0] == field:
            return row
    raise AssertionError(f"unknown metadata field {field!r}")  # pragma: no cover - ops/ validates


def _set_xmp_field(xmp: Any, attr: str, field: str, value: str | None) -> None:
    """Apply one D2.1 alignment row's XMP half. ``field`` selects the SHAPE
    (`dc_title`/`dc_description` are LangAlt dicts comparing `x-default`;
    `dc_creator` is a Seq list; everything else is a plain string) -- the
    XmpInformation setters themselves do not infer a shape from the
    property name, so this dispatch is what keeps D2.1's own table honest.
    ``value=None`` clears the property (every setter below accepts
    ``Optional[...]``, verified against `pypdf` 6.19.0's own source)."""
    if field in ("title", "subject"):
        setattr(xmp, attr, {"x-default": value} if value is not None else None)
    elif field == "author":
        setattr(xmp, attr, [value] if value is not None else None)
    else:
        setattr(xmp, attr, value)


def _info_report_dict(reader: PdfReader) -> dict[str, str]:
    """D2.1's `info` half: `/Info` entries, `/`-prefix stripped, every value
    stringified. Deliberately NOT `_metadata()` above -- that helper feeds
    the already-published, golden-tested `info` verb and stays untouched by
    this spec; this is `meta get`'s own, slash-stripped shape."""
    raw = reader.metadata
    if raw is None:
        return {}
    return {str(key).lstrip("/"): str(value) for key, value in raw.items() if value is not None}


def _metadata_stream_bytes(reader: PdfReader) -> tuple[bool, bytes | None]:
    """PDF-155 D1: the ``/Root /Metadata`` stream's decoded (and, for an
    encrypted reader, decrypted) bytes, read WITHOUT parsing them.

    ``(False, None)`` iff the catalogue has no ``/Metadata`` entry or it does
    not resolve to a stream (no packet). ``(True, data)`` when the bytes read.
    ``(True, None)`` when a packet is present but its bytes could not be read.

    ORDERING RULE: callers touch ``reader.xmp_metadata`` FIRST. That access
    sets pypdf's ``/EncryptMetadata false`` override; a raw ``get_data()``
    before it returns garbage on those files."""
    from pypdf.generic import StreamObject

    try:
        root: Any = reader.trailer["/Root"].get_object()
        entry = root.get("/Metadata")
        if entry is None:
            return False, None
        stream = entry.get_object()
    except Exception:
        return False, None
    if not isinstance(stream, StreamObject):
        return False, None
    try:
        data = stream.get_data()
    except Exception:
        return True, None
    return (True, bytes(data)) if isinstance(data, (bytes, bytearray)) else (True, None)


def _fields_from_normalised_copy(xmp: Any) -> Any:
    """PDF-155 D2: when NO ``rdf:Description`` has ``rdf:about=""`` (every one
    describes a non-empty ``rdf:about``), an ``XmpInformation`` over a DETACHED
    copy whose ``rdf:about`` values are blanked (pypdf's getters only read
    ``about=""`` Descriptions, so such a packet reads as all-empty). A packet
    with at least one ``about=""`` Description is read exactly as before, so
    every shape that already read correctly reports byte-identical fields.
    Returns *xmp* itself when no normalisation is needed or it cannot be done:
    a valid packet is never demoted."""
    try:
        descriptions = _descriptions(xmp)
        if not descriptions or any(
            d.getAttributeNS(_RDF_NAMESPACE, "about") == "" for d in descriptions
        ):
            return xmp
        stream = getattr(xmp, "stream", None)
        if stream is None:
            return xmp
        copy = _xmp_over(bytes(stream.get_data()))
        for description in _descriptions(copy):
            description.setAttributeNS(_RDF_NAMESPACE, "rdf:about", "")
        return _xmp_over(_serialize_xmp(copy))
    except Exception:
        return xmp


def _xmp_report_fields(
    reader: PdfReader,
) -> tuple[dict[str, object] | None, str | None, str | None]:
    """D2.1's `xmp` half plus the raw packet text plus (PDF-155 D3) at most one
    warning: ``(None, None, None)`` when the document carries no XMP packet at
    all; ``(None, raw, W_XMP_NOT_WELL_FORMED)`` for a packet pypdf cannot parse;
    ``(None, None, W_XMP_UNREADABLE)`` when the packet's bytes cannot be read."""
    try:
        xmp = reader.xmp_metadata
    # Malformed XMP is not a malformed document (mirrors `_xmp()` below) -- but
    # it is a PRESENT packet, and is reported as one.
    except Exception:
        present, data = _metadata_stream_bytes(reader)
        if not present:
            return None, None, None
        if data is None:
            return None, None, W_XMP_UNREADABLE
        return None, data.decode("utf-8", errors="replace"), W_XMP_NOT_WELL_FORMED
    if xmp is None:
        return None, None, None
    raw = _xmp(reader)  # the existing, pinned helper -- reused, not re-derived
    source = _fields_from_normalised_copy(xmp)
    fields: dict[str, object] = {}
    for field, _info_name, xmp_attr in _ALIGNMENT:
        try:
            fields[field] = getattr(source, xmp_attr)
        except Exception:
            fields[field] = None
    return fields, raw, None


def _residual_surfaces(reader: PdfReader, chain: _XrefChain) -> dict[str, object]:
    """D2.4: the surfaces `--clear-all` does NOT clear, detected so they are
    REPORTED rather than merely disclaimed. Cheap, pypdf-only detection,
    exactly as D2.4 names it: `"/Metadata" in page`, `"/PieceInfo" in page`,
    `"/PieceInfo" in root`, an `/Annots` entry carrying `/T`,
    `/Names /EmbeddedFiles`, `/ID` in the trailer."""
    root: Any = reader.trailer["/Root"].get_object()
    page_xmp_pages: list[int] = []
    page_piece_info_pages: list[int] = []
    annotation_authors = 0
    for index, page in enumerate(reader.pages, start=1):
        if "/Metadata" in page:
            page_xmp_pages.append(index)
        if "/PieceInfo" in page:
            page_piece_info_pages.append(index)
        annots = page.get("/Annots")
        if annots is not None:
            for annot_ref in annots.get_object():
                annot = annot_ref.get_object()
                if "/T" in annot:
                    annotation_authors += 1
    doc_piece_info = "/PieceInfo" in root
    embedded_files = 0
    names = root.get("/Names")
    if names is not None:
        embedded_files_dict = names.get_object().get("/EmbeddedFiles")
        if embedded_files_dict is not None:
            names_array = embedded_files_dict.get_object().get("/Names")
            if names_array is not None:
                embedded_files = len(names_array.get_object()) // 2
    trailer_id = "/ID" in reader.trailer
    return {
        "page_xmp_pages": page_xmp_pages,
        "doc_piece_info": doc_piece_info,
        "page_piece_info_pages": page_piece_info_pages,
        "annotation_authors": annotation_authors,
        "embedded_files": embedded_files,
        "trailer_id": trailer_id,
        # PDF-126: residue no viewer follows -- counts, never contents.
        "unreferenced_metadata": _unreferenced_metadata(reader, chain),
        "prior_revisions": chain.prior_revisions,
    }


# --------------------------------------------------------------------------- #
# PDF-126 -- residue no viewer follows: unreferenced metadata + prior revisions
# --------------------------------------------------------------------------- #
# Everything below parses `reader.stream` -- the BytesIO pypdf already filled --
# so it opens no file (read-seam class: in-memory-parse). pypdf's private
# attributes (`stream`, `xref`, `xref_objStm`) are touched ONLY in this block.

_XREF_WINDOW: Final = 2048
_MAX_SECTIONS: Final = 1024
_STARTXREF_RE: Final = re.compile(rb"startxref\s+(\d+)")
_OBJ_HEADER_RE: Final = re.compile(rb"\s*\d+\s+\d+\s+obj\s*")
_INFO_SHAPED_KEYS: Final = ("/Title", "/Author", "/Subject", "/Keywords", "/Creator", "/Producer")
_ROOT_KEYS: Final = ("/Root", "/Info", "/Encrypt")


class _XrefChain:
    """The newest-first cross-reference sections of a file (D2)."""

    __slots__ = ("complete", "estimated", "prior_revisions", "trailers")

    def __init__(
        self,
        trailers: list[Any],
        complete: bool,
        prior_revisions: int,
        *,
        estimated: bool = False,
    ) -> None:
        self.trailers = trailers
        self.complete = complete
        self.prior_revisions = prior_revisions
        # PDF-158: True exactly when the walk ran, tripped a guard, and the
        # count took the fail-high `startxref` keyword fallback.
        self.estimated = estimated


def _dict_at(data: bytes, offset: int, reader: PdfReader, *, skip_header: bool) -> Any:
    from pypdf.generic import DictionaryObject  # noqa: PLC0415 - lazy engine import

    if skip_header:
        match = _OBJ_HEADER_RE.match(data, offset)
        if match is None:
            raise ValueError("no object header")
        offset = match.end()
    while offset < len(data) and data[offset : offset + 1].isspace():
        offset += 1
    return DictionaryObject.read_from_stream(io.BytesIO(data[offset:]), reader)


def _linearization_end(data: bytes, reader: PdfReader) -> int | None:
    """D3: `/E` of a leading `/Linearized` dict, 0 if unusable, else None."""
    try:
        first = _OBJ_HEADER_RE.search(data, 0, 1024)
        if first is None:
            return None
        head = _dict_at(data, first.start(), reader, skip_header=True)
        if "/Linearized" not in head:
            return None
        end = head.get("/E")
        return int(end) if isinstance(end, int) else 0
    except Exception:
        return None


def _xref_chain(reader: PdfReader) -> _XrefChain:
    """D2: walk the `/Prev` chain by hand on the in-memory stream. Never
    raises; any guard trip marks the chain incomplete and the revision count
    fails HIGH via the `startxref` keyword count."""
    getvalue = getattr(reader.stream, "getvalue", None)
    if getvalue is None:
        return _XrefChain([], False, 0)
    data: bytes = getvalue()
    trailers: list[Any] = []
    offsets: list[int] = []
    complete = True
    try:
        found = _STARTXREF_RE.findall(data[-_XREF_WINDOW:])
        if not found:
            raise ValueError("no startxref")
        offset: int | None = int(found[-1])
        seen: set[int] = set()
        while offset is not None:
            if offset in seen or not 0 <= offset < len(data) or len(offsets) >= _MAX_SECTIONS:
                complete = False
                break
            seen.add(offset)
            if data.startswith(b"xref", offset):
                marker = data.find(b"trailer", offset)
                if marker < 0:
                    raise ValueError("no trailer")
                trailer = _dict_at(data, marker + len(b"trailer"), reader, skip_header=False)
            else:
                trailer = _dict_at(data, offset, reader, skip_header=True)
            trailers.append(trailer)
            offsets.append(offset)
            prev = trailer.get("/Prev")
            offset = int(prev) if isinstance(prev, int) else None
    except Exception:
        complete = False
    end = _linearization_end(data, reader)
    paired = end is not None and len(offsets) >= 2 and any(o < end for o in offsets)
    pair = 1 if paired else 0
    count = max(0, len(offsets) - 1 - pair)
    if not complete:
        count = max(count, data.count(b"startxref") - 1 - pair, 0)
    chain = _XrefChain(trailers, complete, count, estimated=not complete)
    if paired and complete and len(trailers) == 2 and offsets[0] < (end or 0):
        # The newest revision IS the linearized pair: roots come from both.
        chain.trailers = trailers
    else:
        chain.trailers = trailers[:1]
    return chain


def _is_metadata_residue(obj: Any) -> bool:
    from pypdf.generic import DictionaryObject, StreamObject  # noqa: PLC0415

    if isinstance(obj, StreamObject):
        return obj.get("/Type") == "/Metadata"
    if isinstance(obj, DictionaryObject):
        return "/Type" not in obj and any(key in obj for key in _INFO_SHAPED_KEYS)
    return False


def _resolve(reader: PdfReader, ref: Any) -> Any:
    """Best-effort resolve: an unreadable object is skipped, never fatal (D4)."""
    try:
        return reader.get_object(ref)
    except Exception:
        return None


def _unreferenced_metadata(reader: PdfReader, chain: _XrefChain) -> int:
    """D4: count metadata-shaped objects the file lists (freed ones included)
    that the NEWEST revision's trailer does not reach."""
    from pypdf.generic import (  # noqa: PLC0415 - lazy engine import
        ArrayObject,
        DictionaryObject,
        IndirectObject,
    )

    if chain.complete and chain.trailers:
        roots: list[Any] = []
        for trailer in chain.trailers:
            roots.extend(trailer.raw_get(key) for key in _ROOT_KEYS if key in trailer)
    else:
        roots = [reader.trailer.raw_get(key) for key in _ROOT_KEYS if key in reader.trailer]
    reachable: set[int] = set()
    pending: list[Any] = list(roots)
    while pending:
        item = pending.pop()
        if isinstance(item, IndirectObject):
            if item.idnum in reachable:
                continue
            reachable.add(item.idnum)
            item = _resolve(reader, item)
        if isinstance(item, DictionaryObject):
            pending.extend(item.values())
        elif isinstance(item, ArrayObject):
            pending.extend(item)
    population: dict[int, int] = {}
    for gen, entries in reader.xref.items():
        for num in entries:
            population.setdefault(num, gen)
    for num, (_stm, _idx) in reader.xref_objStm.items():
        population.setdefault(num, 0)
    count = 0
    for num, gen in population.items():
        if num in reachable:
            continue
        if _is_metadata_residue(_resolve(reader, IndirectObject(num, gen, reader))):
            count += 1
    return count


def _unlock_with_password(
    reader: PdfReader,
    *,
    password: Secret | None,
    path: str | None,
    message_no_password: str,
    message_wrong_password: str,
) -> None:
    """PDF-37 -- the empty password already failed. Try the supplied secret,
    if any, and raise a message that DIFFERS, byte for byte, between "none
    supplied" and "rejected" (AC6) -- the defect this spec exists to close.
    At `d03bee3` this file's four raise sites emitted the SAME message
    regardless of whether a password was ever given.

    THIS FILE (alongside ``pikepdf_structure.py``) is the only place
    permitted to call :meth:`Secret.reveal` -- widening
    ``tests/test_password_leaks.py::REVEAL_ALLOWLIST`` -- because this
    is the one place pypdf demands a plain ``str``. The value is passed
    straight into ``reader.decrypt(...)`` and never bound to a local that
    outlives the expression, never logged and never returned.

    Never clears *password*: the ops layer that resolved it
    (`ops/document_password.py`) may still need the same secret for a
    second engine call (`rasterize`/`ocr`'s raster pass, `text`/`tables`'
    own extraction engine) and owns its lifecycle end to end.

    Logs the resolution SOURCE (via the caller's already-resolved
    :class:`~pdf_tooling.secret.Secret`, whose ``source`` is safe-to-log by
    construction) and whether verification succeeded -- the two facts X-403
    licenses and whose absence is the defect (AC14) -- and nothing else.
    """
    logger = get_logger("adapters.pypdf")
    if password is None:
        raise AuthError(message_no_password, path=path)
    unlocked = bool(reader.decrypt(password.reveal()))
    logger.debug("password resolved from %s; password_verified: %s", password.source, unlocked)
    if not unlocked:
        raise AuthError(message_wrong_password, path=path)


def _file_ids_attr(writer: Any) -> str:
    """The pypdf attribute that holds the trailer /ID array: `_file_identifiers`
    (pypdf >= 7.2) or `_ID` (before 7.2). FAIL-CLOSED like
    `_drop_unreachable`: a pypdf that has neither raises AttributeError at the
    first write instead of silently dropping or ignoring /ID."""
    for name in ("_file_identifiers", "_ID"):
        if hasattr(writer, name):
            return name
    raise AttributeError("PdfWriter has neither '_file_identifiers' nor '_ID'")


def _lists_of(page: Any) -> tuple[str, ...]:
    """The lists in the `/Resources` of *page*, but not the empty ones: they add nothing."""
    from pypdf.generic import DictionaryObject

    resources = page["/Resources"] if "/Resources" in page else None
    if not isinstance(resources, DictionaryObject):
        return ()
    return tuple(key for key in resources if resources[key] != DictionaryObject())


def _refuse_lost_lists(
    page: Any, name: str, lists: Collection[str], path: str | None = None
) -> None:
    """Refuse *page*, still in its reader, if one of *lists* in its `/Resources` would lose content.

    A list that is null, or names an object that is not there, is valid and empty (`B-669`). pypdf
    also reads a reference with a wrong generation as null. Other readers ignore the generation and
    draw with the list, so the output, or a report, would lack something that the source shows.
    """
    from pypdf.generic import DictionaryObject, IndirectObject, is_null_or_none

    resources = page["/Resources"] if "/Resources" in page else None
    if not isinstance(resources, DictionaryObject):
        return
    for key in lists:
        named = resources.raw_get(key) if key in _LISTS and key in resources else None
        if not isinstance(named, IndirectObject) or not is_null_or_none(resources[key]):
            continue
        reader, number = named.pdf, named.idnum
        others = {generation for generation, table in reader.xref.items() if number in table}
        others |= {0} if number in reader.xref_objStm else set()
        for generation in others - {named.generation}:
            found: Any = reader.get_object(IndirectObject(number, generation, reader))
            # An object with a `/Type`, or a stream, is no list: the number was used again.
            if type(found) is DictionaryObject and "/Type" not in found:
                raise FailureError(f"could not read PDF: {name} {_LOST_RESOURCES}", path=path)


def _own_resources(writer: Any, page: Any, layer_page: Any, copies: dict[int, Any]) -> None:
    """Give *page* a copy of its `/Resources`, before `merge_page` adds the layer's to it in place.

    A page that is not chosen may use the same dictionary, or one inside it (`B-667`). Pages that
    shared one share the copy, or the file could grow with the number of pages times the number
    of names. *copies* holds the copies for all layers of the output: `watermark` adds one for each
    page size, and `ocr` one for each page.

    `merge_page` cannot read a list that is null, on either page. That is an empty list (`B-669`),
    so it is taken out.
    """
    from pypdf.generic import (
        ArrayObject,
        DictionaryObject,
        IndirectObject,
        NameObject,
        is_null_or_none,
    )

    resources = page["/Resources"] if "/Resources" in page else None
    added = layer_page["/Resources"] if "/Resources" in layer_page else None
    if not isinstance(added, DictionaryObject):
        added = DictionaryObject()
    for key in list(added):
        if is_null_or_none(added[key]):
            del added[key]

    def copied(value: Any) -> Any:
        original = value.get_object()
        if id(original) not in copies:
            if isinstance(original, ArrayObject):
                copy: Any = ArrayObject(list.__iter__(original))
            elif isinstance(original, DictionaryObject):
                copy = DictionaryObject(original)
            else:
                return value
            if original is resources:
                copy.pop("/Resources", None)  # damaged: a page is named, which would contain itself
            # With the original, or another object could get its `id`. A later layer finds the copy.
            copies[id(original)] = original, copy
            copies[id(copy)] = copy, copy
        copy = copies[id(original)][1]
        # A page can hold a dictionary that its own `/Font` refers to: a reference stays one, or
        # the copy would contain itself.
        return writer._add_object(copy) if isinstance(value, IndirectObject) else copy  # noqa: SLF001

    if isinstance(resources, DictionaryObject):
        page[NameObject("/Resources")] = copied(page.raw_get("/Resources"))
        own: Any = page["/Resources"]
        for key in added:  # also for a copy that was made for another layer, with other lists
            if key in own and is_null_or_none(own[key]):
                del own[key]
            elif key in own:
                own[NameObject(key)] = copied(own.raw_get(key))


def _take_notes(layer_page: Any) -> list[tuple[int | None, Any]]:
    """Take the notes (links, stamps, form fields) out of *layer_page*, each with its object number.

    `merge_page` copies a note that is written directly in the list by code for a page without a
    writer. That keeps the layer's object numbers, which name other objects in the output
    (`B-663`). So `_draw_notes` copies them all.
    """
    from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject

    entries = layer_page.pop("/Annots", None)
    entries = None if entries is None else entries.get_object()
    if not isinstance(entries, ArrayObject):
        return []
    return [
        (entry.idnum if isinstance(entry, IndirectObject) else None, note)
        for entry in list.__iter__(entries)
        if isinstance(note := entry.get_object(), DictionaryObject)
    ]


def _references(value: Any) -> Iterator[Any]:
    """Every reference in *value*, also in the lists and dictionaries written directly in it."""
    from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject

    waiting = [value]
    while waiting:
        value = waiting.pop()
        if isinstance(value, IndirectObject):
            yield value
        elif isinstance(value, DictionaryObject):
            waiting.extend(value.values())
        elif isinstance(value, ArrayObject):
            waiting.extend(list.__iter__(value))


def _leading_back(notes: list[tuple[int | None, Any]], drawn: int) -> set[int]:
    """The numbers of the objects that lead from *notes* to one of them, or to page *drawn*.

    An action that several notes use is one. Each page needs its own copy of them.
    """
    from pypdf.generic import IndirectObject

    windows = [note.raw_get("/Popup") for _, note in notes if "/Popup" in note]
    targets = {drawn, *(number for number, _ in notes if number is not None)}
    targets |= {window.idnum for window in windows if isinstance(window, IndirectObject)}
    named_by: dict[int, list[int]] = {}
    seen, waiting = {drawn}, list(notes)
    while waiting:
        number, value = waiting.pop()
        for reference in _references(value):
            if number is not None:
                named_by.setdefault(reference.idnum, []).append(number)
            if reference.idnum not in seen:
                seen.add(reference.idnum)
                waiting.append((reference.idnum, reference.get_object()))
    leading: set[int] = set()
    found = list(targets)
    while found:
        for number in named_by.get(found.pop(), ()):
            if number not in leading:
                leading.add(number)
                found.append(number)
    return leading


def _draw_notes(
    writer: Any, page: Any, notes: list[tuple[int | None, Any]], drawn: int, leading: set[int]
) -> None:
    """Add a copy of each of *notes* to *page*, in a list of the page's own (`B-667`).

    What refers to the notes' own page, number *drawn*, or to one of the notes, refers to *page* or
    to the copy, wherever it stands. So the objects that lead there (*leading*) are copied for each
    page. All others, such as drawings, are one object for all pages.
    """
    from pypdf.generic import (
        ArrayObject,
        DictionaryObject,
        IndirectObject,
        NameObject,
        StreamObject,
    )

    if not notes:
        return
    known: dict[int, Any] = {}  # by the number in the layer: what it is on this page
    waiting: list[tuple[Any, Any, Collection[str]]] = []

    def begun(source: Any, without: Collection[str] = ()) -> Any:
        """An empty copy, filled below: an object can lead to itself."""
        copy: Any = ArrayObject() if isinstance(source, ArrayObject) else DictionaryObject()
        if isinstance(source, StreamObject):  # its data only: `1` ignores the key on this level
            ignored = [item for key in source for item in (1, key)]
            copy = source.clone(writer, force_duplicate=True, ignore_fields=ignored)
        waiting.append((source, copy, without))
        return copy

    def placed(value: Any) -> Any:
        if isinstance(value, IndirectObject):
            if value.idnum in leading and value.idnum not in known:
                known[value.idnum] = writer._add_object(begun(value.get_object()))  # noqa: SLF001
            if value.idnum in known:
                return known[value.idnum]
        elif isinstance(value, (ArrayObject, DictionaryObject)):
            return begun(value)
        return value.clone(writer, force_duplicate=True)

    copies = []
    for number, note in notes:
        # `/StructParent` is a number in the structure of the stamp file, which is not copied.
        copy = begun(note, ("/P", "/Popup", "/StructParent"))
        copies.append(writer._add_object(copy))  # noqa: SLF001
        if number is not None:
            known[number] = copies[-1]
    listed, windows = set(known), []
    for (_, note), reference in zip(notes, copies, strict=True):
        window = note.get("/Popup")
        window = None if window is None else window.get_object()
        if not isinstance(window, DictionaryObject):
            continue
        named = note.raw_get("/Popup")
        number = named.idnum if isinstance(named, IndirectObject) else None
        if number in listed:
            windows.append((reference, known[number]))
            continue
        own = writer._add_object(begun(window))  # noqa: SLF001
        windows.append((reference, own))
        if number is not None:
            known.setdefault(number, own)
    known[drawn] = page.indirect_reference
    while waiting:
        source, copy, without = waiting.pop()
        if isinstance(source, ArrayObject):
            copy.extend(placed(value) for value in list.__iter__(source))
        else:
            for key in source:
                if key not in without:
                    copy[NameObject(key)] = placed(source.raw_get(key))
    for reference in copies:
        reference.get_object()[NameObject("/P")] = page.indirect_reference
    for reference, own in windows:  # each page's own: it names its note
        own.get_object()[NameObject("/Parent")] = reference
        reference.get_object()[NameObject("/Popup")] = own
    present = page.get("/Annots")
    present = None if present is None else present.get_object()
    entries = ArrayObject(list.__iter__(present) if isinstance(present, ArrayObject) else ())
    entries.extend(copies)
    page[NameObject("/Annots")] = entries


def _drop_unreachable(writer: Any) -> None:
    """Null every object of ``writer`` that the trailer does not reach (PDF-121).

    ``PdfWriter.write`` serialises every non-``None`` entry of ``writer._objects``,
    reachable or not. ``PdfWriter(clone_from=reader)`` clones the catalogue graph,
    so a ``/Metadata`` stream the caller later unlinks (``meta set --clear-all``,
    ledger ``350c89b83c``) is still written, byte for byte, as an orphan; and
    ``_carry_donor_metadata``'s ``/Info`` clone is registered as a new object that
    pypdf's ``_info`` setter then copies from, leaving the clone behind (ledger
    ``23659a085e``). One sweep at the serialiser closes both.

    Roots are ``/Root``, ``/Info``, the trailer ``/ID`` and ``/Encrypt``. The walk
    is iterative, follows only references that belong to ``writer`` (a reference
    into a reader is cloned in by pypdf's own write pass, so it is reachable by
    construction), and reads no stream data -- a malformed packet cannot make it
    raise. Dropped ids become free xref entries; object numbers do not shift.

    FAIL-CLOSED: the pypdf privates are read directly, with no default and no
    ``except``. A pypdf that renames one raises ``AttributeError`` at the first
    write instead of silently skipping the sweep (``tests/unit/
    test_pdf121_drop_unreachable.py`` pins this).
    """
    from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject

    objects = writer._objects  # noqa: SLF001
    file_ids = getattr(writer, _file_ids_attr(writer))
    roots = [writer._root_object, writer._info_obj, file_ids, writer._encrypt_entry]  # noqa: SLF001
    pinned = {id(root) for root in roots if root is not None}
    stack = [root for root in roots if root is not None]
    keep: set[int] = set()
    while stack:
        node = stack.pop()
        if isinstance(node, IndirectObject):
            if node.pdf is not writer or node.idnum in keep:
                continue
            keep.add(node.idnum)
            stack.append(objects[node.idnum - 1] if 0 < node.idnum <= len(objects) else None)
        elif isinstance(node, DictionaryObject):
            stack.extend(node.values())
        elif isinstance(node, ArrayObject):
            stack.extend(node)
    for index, obj in enumerate(objects):
        if obj is not None and index + 1 not in keep and id(obj) not in pinned:
            objects[index] = None


#: ``/Type`` of the objects that are pages, or that belong to the document and not to a page.
_NOT_PART_OF_A_PAGE: Final[frozenset[str]] = frozenset(
    ("/Catalog", "/Outlines", "/Pages", "/Template", "/Thread", "/Bead")
    + ("/StructTreeRoot", "/StructElem", "/MCR", "/OBJR", "/DPart", "/DPartRoot")
)
#: ``/Type /Page`` is a page only with one of these.
_IN_A_PAGE: Final[frozenset[str]] = frozenset(
    ("/Parent", "/Contents", "/MediaBox", "/Resources", "/Annots")
)
_FIELD_TYPES: Final = ("/Btn", "/Tx", "/Ch", "/Sig")


def _listed(waiting: list[Any]) -> tuple[set[int], list[Any]]:
    """The object numbers in lists such as ``/Annots``, and the dictionaries that they lead to."""
    from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject

    numbers: set[int] = set()
    entries = []
    while waiting:
        entry = waiting.pop()
        if isinstance(entry, IndirectObject):
            if entry.idnum in numbers:
                continue
            numbers.add(entry.idnum)
            entry = entry.get_object()
        if isinstance(entry, ArrayObject):
            waiting += entry
        elif isinstance(entry, DictionaryObject):
            entries.append(entry)
    return numbers, entries


@contextlib.contextmanager
def _only_pages(reader: Any, page_numbers: Sequence[int], *, info: bool = False) -> Iterator[None]:
    """While this is open, ``reader`` reads the pages not in ``page_numbers`` as null (PDF-192).

    A page can refer to any object: a link to its target page, a reply to the note it answers. The
    copy of the pages ends there. If all pages are picked, only the pages themselves read as null:
    `add_page` copies each on its own. Otherwise, so do a note, a form field and the like that are
    part of another page, and what is part of the document: its structure, or an article.
    ``/Type`` is optional in most of these objects, so each kind is also known by entries that only
    it has. Their values are looked at too, because the names in ``/Resources`` and ``/AP`` can be
    any words. ``info`` is for copying ``/Info``, whose entries can look like anything: there, only
    the types and the lists of the pages count.
    """
    from pypdf.generic import (
        ArrayObject,
        DictionaryObject,
        IndirectObject,
        NameObject,
        NullObject,
        StreamObject,
    )

    def numbers_in(node: Any, *keys: str) -> set[int]:
        # What a page inherits, pypdf has put into it as the object itself, with its reference.
        values = [node.raw_get(key) for key in keys if key in node]
        references = [getattr(value, "indirect_reference", None) for value in values]
        return {reference.idnum for reference in references if reference is not None}

    #: What pypdf reads as a dictionary without a check. In place of these comes an empty one.
    dictionaries: set[int] = set()
    waiting = []
    #: What the place alone shows to be the pages' own, whatever it looks like.
    own: set[int] = set()
    pages = [reader.pages[number - 1] for number in page_numbers]
    for page in pages:
        waiting += [page.raw_get(key) for key in ("/Annots", "/B", "/DPart") if key in page]
        resources = _resolved(page, "/Resources")
        dictionaries |= numbers_in(page, "/Resources")
        if isinstance(resources, DictionaryObject):
            dictionaries |= numbers_in(resources, *resources)
            properties = _resolved(resources, "/Properties")
            if isinstance(properties, DictionaryObject):  # of marked content: any entries
                own |= numbers_in(properties, *properties)
    listed, notes = _listed(waiting)
    own |= listed
    own_popups: set[int] = set()
    for note in notes:
        dictionaries |= numbers_in(note, "/A", "/Popup")
        own_popups |= numbers_in(note, "/Popup")
    in_lists, popups = reader.listed_notes or (frozenset(), frozenset())
    #: What the notes of the document have in their lists. A window counts where its note is.
    listed_notes = in_lists | (popups - own_popups)
    picked = {page.indirect_reference.idnum for page in pages if page.indirect_reference}
    all_pages = len(set(page_numbers)) == len(reader.pages)
    shown: dict[int, bool] = {}
    unread: list[Exception] = []

    def has(entries: Any, **kinds: Any) -> bool:
        return all(isinstance(_resolved(entries, f"/{key}"), kind) for key, kind in kinds.items())

    def type_of(node: Any) -> str:
        kind = _resolved(node, "/Type") if isinstance(node, DictionaryObject) else None
        return kind if isinstance(kind, NameObject) else ""  # not text, as `/Info` can have

    def first_of(values: Any) -> Any:
        """The first element of a list. Like any value, it can be an object of its own."""
        try:
            return values[0].get_object() if isinstance(values, ArrayObject) and values else None
        except Exception as error:  # damaged: raised if the list is copied, as it is read then
            unread.append(error)
            return None

    def has_box(entries: Any, key: str) -> bool:
        """Whether ``key`` is a rectangle. A colour space is a list too, but starts with a name."""
        box = _resolved(entries, key) if isinstance(entries, DictionaryObject) else None
        return isinstance(first_of(box), (int, float))

    def in_article(node: Any) -> bool:
        return has(node, N=DictionaryObject, V=DictionaryObject) and has_box(node, "/R")

    def is_field(node: Any) -> bool:
        """Whether this is a form field. A field can have its ``/FT`` from its parent."""
        named, below = has(node, T=(str, bytes)), has(node, Parent=DictionaryObject)
        several = has(node, Kids=ArrayObject)
        if has(node, FT=NameObject) and node["/FT"] in _FIELD_TYPES:
            return True
        return (named and several) or (below and (named or several))

    def below(field: Any) -> set[int]:
        """The numbers of all parts of a form field, down to one that a page shows."""
        parts: set[int] = set()
        fields = [field]
        while fields and parts.isdisjoint(own):
            kids = _resolved(fields.pop(), "/Kids")
            for kid in kids if isinstance(kids, ArrayObject) else ():
                if isinstance(kid, IndirectObject) and kid.idnum not in parts:
                    parts.add(kid.idnum)
                    node = kid.get_object()
                    fields += [node] if isinstance(node, DictionaryObject) else []
        return parts

    def is_shown(number: int, field: Any) -> bool:
        """Whether one of the pages shows ``field``, a form field that is no annotation itself."""
        if number not in shown:
            shown[number] = not below(field).isdisjoint(own)
        return shown[number]

    def of_another_page(number: int, note: Any) -> bool:
        """Whether an annotation that no picked page lists can belong to another page."""
        if number in listed_notes:
            return True
        if isinstance(_resolved(note, "/P"), DictionaryObject):
            return numbers_in(note, "/P").isdisjoint(picked)
        kind = _resolved(note, "/Subtype")
        holder = _resolved(note, "/Parent") if kind == "/Popup" else None
        if isinstance(holder, DictionaryObject):  # the annotation that this is the window of
            above = numbers_in(note, "/Parent")
            if not above or _resolved(holder, "/Subtype") == "/Popup":
                return number not in own_popups
            return any(left_out(each, holder) for each in above)
        return reader.listed_notes is None or kind not in ("/Screen", "/Popup")

    def of_a_field_there(field: Any) -> bool:
        """Whether another page lists a part of this form field, and no picked page does."""
        parts = below(field) if is_field(field) else set()
        return parts.isdisjoint(own) and not parts.isdisjoint(listed_notes)

    def left_out(number: int, node: Any) -> bool:
        if number in reader.page_objects:
            return True  # a page that is copied is not read here
        if all_pages or number in own or not isinstance(node, DictionaryObject):
            return False
        if isinstance(node, StreamObject):
            return False
        kind = type_of(node)
        if kind == "/Page":  # also the type of an artifact, in the properties of marked content
            return not _IN_A_PAGE.isdisjoint(node)
        if info:
            on_a_page = not numbers_in(node, "/P").isdisjoint(reader.page_objects)
            noted = kind == "/Annot" or (on_a_page and has_box(node, "/Rect"))
            noted = noted or number in listed_notes
            by_type = kind in _NOT_PART_OF_A_PAGE or has_box(node, "/MediaBox")
            return by_type or (of_another_page(number, node) if noted else of_a_field_there(node))
        if kind in _NOT_PART_OF_A_PAGE:
            return True
        if in_article(node) or (has(node, F=DictionaryObject) and in_article(node["/F"])):
            return True
        if has_box(node, "/MediaBox") or has(node, Kids=ArrayObject, Count=int):
            return True  # a page or a part of the page tree
        if kind == "/Annot" or (has_box(node, "/Rect") and has(node, Subtype=NameObject)):
            return of_another_page(number, node)
        if is_field(node):
            return not is_shown(number, node)
        above = _resolved(node, "/P")
        if has(node, S=NameObject, P=DictionaryObject) and "/K" in above:
            # A part of the structure. The settings of a video have a `/K` too, which is a number.
            return has(above, S=NameObject) or not has(above, K=int)
        groups = _resolved(node, "/DParts")
        if isinstance(first_of(groups), ArrayObject):
            return True  # a part of the document that has parts. A colour space starts with a name
        # A part of the structure names its page in `/Pg`, a part of the document in `/Start`.
        return not numbers_in(node, "/Pg", "/Start").isdisjoint(reader.page_objects)

    def as_copied(number: int, node: Any) -> Any:
        reader.as_copied = None  # the questions above are about the objects as they are
        unread.clear()
        try:
            if not left_out(number, node):
                if unread:
                    raise unread[0]
                return node
            nothing = DictionaryObject() if number in dictionaries else NullObject()
            # With the reference of the object, pypdf copies it once.
            nothing.indirect_reference = IndirectObject(number, 0, reader)
            return nothing
        finally:
            reader.as_copied = as_copied

    inherited = []
    own_info = reader.trailer.get("/Info") if info else None  # raw
    if isinstance(own_info, IndirectObject):
        node = own_info.get_object()
        if not has_box(node, "/Rect") and type_of(node) not in _NOT_PART_OF_A_PAGE:
            own.add(own_info.idnum)
    reader.as_copied = as_copied
    try:
        for page in pages:
            numbers = numbers_in(page, "/Resources")
            resources = page.raw_get("/Resources") if numbers else None
            if isinstance(resources, DictionaryObject):  # the object itself, so not read again
                inherited.append((page, resources))
                page[NameObject("/Resources")] = as_copied(min(numbers), resources)
        yield
    finally:
        reader.as_copied = None
        for page, resources in reversed(inherited):
            page[NameObject("/Resources")] = resources


def _donor_id_array(reader: Any) -> Any:
    """PDF-183: the donor's trailer /ID[0] as a FRESH direct [id0 id0] array,
    or None when the donor has no usable /ID (absent, not an array of >= 2
    strings, ID[0] non-empty). Resolves an indirect array; never clones the source object, so
    no unreferenced copy can be written (contrast B-466's clone path)."""
    from pypdf.errors import PyPdfError
    from pypdf.generic import ArrayObject, ByteStringObject, TextStringObject

    raw = reader.trailer.get("/ID")
    try:
        resolved = None if raw is None else raw.get_object()
        if not isinstance(resolved, ArrayObject) or len(resolved) < 2:
            return None
        elements = [element.get_object() for element in resolved[:2]]
    except (AttributeError, PyPdfError):
        return None  # 1.5.0 never read it: an /ID that cannot be read is no reason to fail
    first = elements[0]
    if not all(isinstance(element, ByteStringObject | TextStringObject) for element in elements):
        return None
    if isinstance(first, TextStringObject):
        id0 = first.original_bytes  # the bytes as read; get_original_bytes() re-encodes the text
    else:
        id0 = bytes(first)
    if not id0:
        return None  # a zero-length ID[0] is unusable, like every other malformed shape
    return ArrayObject([ByteStringObject(id0), ByteStringObject(id0)])


def _content_checksum(writer: Any) -> Any:
    """pypdf 6.21.4's `PdfWriter._compute_document_identifier`, ported: the MD5
    hex digest of the serialised body, without xref or trailer. pypdf 7 replaced
    it with random bytes, which would make two runs differ (PDF-186)."""
    import hashlib

    from pypdf.generic import ByteStringObject

    stream = io.BytesIO()
    getattr(writer, _STRUCTURE_WRITER)(stream)
    digest = hashlib.md5(stream.getvalue(), usedforsecurity=False).hexdigest()
    return ByteStringObject(digest.encode("utf8"))


def _finish_identifiers(writer: Any) -> None:
    """PDF-183 (ISO 32000-2 section 14.4): keep ID[0], set ID[1] to the content
    checksum (`_content_checksum`, deterministic). With no carried ID the output
    gets none (PDF-191): encryption keeps ID[0] readable, so a checksum there
    would let anyone test guesses about the plain content."""
    from pypdf.generic import ArrayObject

    slot = _file_ids_attr(writer)
    current = getattr(writer, slot)
    if current:
        setattr(writer, slot, ArrayObject((current[0], _content_checksum(writer))))


class PypdfStructureAdapter:
    """The pypdf-backed ``StructureEngine``."""

    kind: Final[str] = "python-package"

    @property
    def adapter_name(self) -> str:
        return _NAME

    def capabilities(self) -> frozenset[str]:
        return _CAPABILITIES

    def probe(self) -> AdapterProbe:
        return package_probe(_MODULE, _DISTRIBUTION)

    def read_document_info(
        self,
        path: Path,
        *,
        fonts: bool = False,
        pages: bool = False,
        linearized: bool = False,
        password: Secret | None = None,
    ) -> DocumentInfo:
        """Assemble a :class:`DocumentInfo` for one document.

        Args:
            path: An existing regular file. Validation of the operand — missing
                path (exit 4), directory (exit 2) — belongs to the caller, which
                is the only place that knows how many operands there were.
            fonts: Populate ``fonts``. Off by default because it walks every
                page's resource dictionary.
            pages: Populate ``pages`` with a :class:`PageInfo` each. Off by
                default because ``has_text`` costs a text extraction per page.
            linearized: The already-resolved answer from the port that owns the
                ``linearized`` capability. Passed in rather than computed here
                on purpose: pypdf cannot answer it, and an adapter that guessed
                would be exactly the silent degradation this product refuses.

        Raises:
            AuthError: Exit 6 — a user password is required and none was
                supplied. This adapter never asks for one; ``PLAN.md`` §5.7's
                resolution chain belongs to PDF-13.
            FailureError: Exit 1 — the document is malformed or unreadable.
                ``PDF-12``'s ``repair`` acceptance depends on this being 1.
        """
        from pypdf.errors import PdfReadError

        PdfReader = _reader_class()

        logger = get_logger("adapters.pypdf")
        size_bytes = path.stat().st_size

        try:
            reader = PdfReader(str(path))
        except PdfReadError as error:
            raise FailureError(f"could not read PDF: {error}", path=str(path)) from error
        except OSError as error:
            # PDF-26 §D3: already exit 1, now correctly CLASSIFIED -- an
            # unreadable source is `SourceUnreadableError`, not a generic
            # parse failure. The integer is unchanged.
            raise source_read_error(path, error) from error
        except ValueError as error:
            raise FailureError(f"could not read PDF: {error}", path=str(path)) from error

        encrypted = bool(reader.is_encrypted)
        algorithm: str | None = None
        if encrypted:
            encryption_dict = reader.trailer.get("/Encrypt")
            algorithm, warning = _algorithm(
                encryption_dict.get_object() if encryption_dict is not None else None
            )
            if warning:
                logger.warning("%s: %s", path, warning)
            # The empty user password is tried once, unconditionally. That is
            # what makes `info` work on the common "owner password only,
            # permissions-restricted" document without a credential -- PLAN.md
            # §5.7's "report the permission bits without needing the owner
            # password where the format allows". A user-password-protected file
            # returns NOT_DECRYPTED here and becomes exit 6.
            try:
                unlocked = bool(reader.decrypt(""))
            # Any failure at all means "still locked"; the reason is a debug detail.
            except Exception as error:
                logger.debug("%s: decrypt('') raised %s", path, error)
                unlocked = False
            if not unlocked:
                _unlock_with_password(
                    reader,
                    password=password,
                    path=str(path),
                    message_no_password=(
                        f"a user password is required to read this document; {PASSWORD_HINT}"
                    ),
                    message_wrong_password=(
                        f"the supplied password did not unlock this document; {PASSWORD_HINT}"
                    ),
                )

        try:
            page_count = len(reader.pages)
            version = _pdf_version(reader.pdf_header)
            # `user_access_permissions` is Optional even on an encrypted file:
            # a non-standard security handler need not carry /P at all. That is
            # exactly the "empty tuple when unknown" case, not a crash.
            raw_permissions = reader.user_access_permissions if encrypted else None
            permissions = _decode_permissions(
                int(raw_permissions) if raw_permissions is not None else None
            )
            root = reader.root_object
            acroform = root.get("/AcroForm")
            acroform_obj = acroform.get_object() if acroform is not None else None
            fields = acroform_obj.get("/Fields") if acroform_obj is not None else None
            has_forms = bool(fields is not None and len(fields.get_object()) > 0)
            has_signature = _has_signature(acroform_obj, fields)
            xmp = _xmp(reader)
            font_names = _fonts(reader) if fonts else ()
            page_details = (
                tuple(
                    _page_info(index, page, str(path))
                    for index, page in enumerate(reader.pages, start=1)
                )
                if pages
                else ()
            )
            document_metadata = _metadata(reader)
            _refuse_a_wrong_report(reader)
        except PdfReadError as error:
            raise FailureError(f"could not read PDF: {error}", path=str(path)) from error
        except (KeyError, TypeError, ValueError, OSError) as error:
            raise FailureError(f"could not read PDF: {error}", path=str(path)) from error

        return DocumentInfo(
            path=str(path),
            size_bytes=size_bytes,
            page_count=page_count,
            pdf_version=version,
            encrypted=encrypted,
            encryption_algorithm=algorithm,
            permissions=permissions,
            linearized=linearized,
            has_signature=has_signature,
            has_forms=has_forms,
            metadata=document_metadata,
            xmp=xmp,
            fonts=font_names,
            pages=page_details,
        )

    def open_document(self, path: Path, *, password: Secret | None = None) -> PypdfOpenDocument:
        """D10's read half — see :class:`PypdfOpenDocument` for the shape.

        Existence and directory checks are the caller's job (they need to know
        how many operands there were, per `ops/inspect.py`'s own precedent) --
        this method's own contract starts at "the path exists and is a file."
        """
        return PypdfOpenDocument(path, password=password)

    def new_writer(self, *, carry_metadata: bool = True) -> PypdfStructureWriter:
        """D10's write half — see :class:`PypdfStructureWriter`."""
        return PypdfStructureWriter(carry_metadata=carry_metadata)

    def compress(self, data: bytes) -> CompressOutcome:
        """PDF-12 explicit refusal (D-12.1) — this adapter never performs the
        `"object-streams"` structural pass; pikepdf does. Silent fallback to a
        different engine is forbidden by `PLAN.md` §5.5."""
        raise EngineMissingError(
            f"compress needs pikepdf's object-streams capability; {_OPTIMIZE_HINT}"
        )

    def repair(self, data: bytes) -> RepairOutcome:
        """PDF-12 explicit refusal (D-12.1) — pypdf has no recovery parser."""
        raise EngineMissingError(f"repair needs pikepdf's recovery parser; {_OPTIMIZE_HINT}")

    def linearize(self, data: bytes) -> bytes:
        """PDF-12 explicit refusal (D-12.1) — pypdf cannot linearize."""
        raise EngineMissingError(
            f"linearize needs pikepdf's linearization support; {_OPTIMIZE_HINT}"
        )

    def downsample_images(
        self,
        data: bytes,
        *,
        mode: str,
        pages: frozenset[int] | None,
        dpi: float,
        quality: int,
        password: Secret | None = None,
    ) -> ImagePassOutcome:
        """The `"image-pass"` capability (D-12.2) — `compress --images
        downsample|recompress`'s own pre-pass, over `page.images[i].replace(...)`.

        ``downsample``: for each in-scope image whose pixel width exceeds
        ``dpi x page_width_inches`` (the PAGE box, never the placement rect
        -- D-12.2's stated, conservative limitation), resample with
        `Image.LANCZOS` to that width, preserving aspect ratio, and
        re-embed. An image at or under the threshold is left untouched.

        ``recompress``: every in-scope image is re-embedded at ``quality``,
        pixel dimensions unchanged.

        Images that cannot be re-encoded as JPEG without losing information
        -- an alpha channel, bilevel, `CCITTFaxDecode` or `JBIG2Decode` --
        are skipped, counted, and never touched.
        """
        from PIL import Image
        from pypdf import PdfWriter, apply_configuration
        from pypdf.errors import PyPdfError

        PdfReader = _reader_class()

        # PDF-176: the engine's own read errors end in the typed envelope, not a
        # raw traceback. `AuthError` from the unlock is ours and propagates
        # untouched. Only READS are belted (construction, unlock, append, the
        # page-tree walk); Pillow re-encode errors inside `replace` stay
        # unbelted -- `_should_skip_image` gates them and hiding one hides a bug.
        #
        # PDF-190: three statements here run only pypdf code, which raises many classes
        # on a damaged or unusual file: `PdfReader(...)`, `writer.append(...)` and
        # `page.images` (in `_read_page_images`). No other code shares their
        # `except Exception`. Everything else names its classes, so that a mistake of
        # ours still ends in a traceback.
        try:
            reader = PdfReader(io.BytesIO(data))
        except Exception as error:
            detail = str(error) or type(error).__name__
            raise FailureError(f"could not read PDF: {detail}") from error
        try:
            if reader.is_encrypted:
                try:
                    unlocked = bool(reader.decrypt(""))
                except Exception as error:
                    get_logger("adapters.pypdf").debug("decrypt('') raised %s", error)
                    unlocked = False
                if not unlocked:
                    _unlock_with_password(
                        reader,
                        password=password,
                        path=None,
                        message_no_password=(
                            f"a password is required to compress this document; {PASSWORD_HINT}"
                        ),
                        message_wrong_password=(
                            f"the supplied password did not unlock this document; {PASSWORD_HINT}"
                        ),
                    )
        except PyPdfError as error:
            raise FailureError(f"could not read PDF: {error}") from error
        except (KeyError, TypeError, ValueError, OSError) as error:
            raise FailureError(f"could not read PDF: {error}") from error
        writer = PdfWriter()
        try:
            writer.append(reader)
        except Exception as error:
            detail = str(error) or type(error).__name__
            raise FailureError(f"could not read PDF: {detail}") from error
        try:
            carried_id = _donor_id_array(reader)
            if carried_id is not None:
                setattr(writer, _file_ids_attr(writer), carried_id)  # PDF-183: keep ID[0]
            page_list = list(writer.pages)
        except PyPdfError as error:
            raise FailureError(f"could not read PDF: {error}") from error
        except (KeyError, TypeError, ValueError, OSError) as error:
            raise FailureError(f"could not read PDF: {error}") from error

        transformed = 0
        skipped = 0
        for page_number, page in enumerate(page_list, start=1):
            if pages is not None and page_number not in pages:
                continue
            try:
                page_width_in = float(page.mediabox.width) / 72.0
                page_images = _read_page_images(page)
            except PyPdfError as error:
                raise FailureError(f"could not read PDF: {error}") from error
            except (KeyError, TypeError, ValueError, OSError) as error:
                raise FailureError(f"could not read PDF: {error}") from error
            threshold_px = dpi * page_width_in
            # `replace` reads back the image it wrote, so it needs the higher limit too.
            for image_file in page_images:
                if _should_skip_image(image_file):
                    skipped += 1
                    continue
                pil_image = image_file.image
                if (
                    pil_image is None
                ):  # pragma: no cover - `_should_skip_image` already refused this
                    continue
                if mode == "recompress":
                    with apply_configuration(image_maximum_buffer_size=_IMAGE_BUFFER_LIMIT):
                        image_file.replace(pil_image, quality=quality)
                    transformed += 1
                    continue
                # mode == "downsample"
                width, height = pil_image.size
                if width <= threshold_px:
                    continue
                new_width = max(1, int(threshold_px))
                new_height = max(1, round(height * new_width / width))
                resized = pil_image.resize((new_width, new_height), Image.Resampling.LANCZOS)
                with apply_configuration(image_maximum_buffer_size=_IMAGE_BUFFER_LIMIT):
                    image_file.replace(resized, quality=quality)
                transformed += 1

        out_buffer = io.BytesIO()
        _finish_identifiers(writer)
        writer.write(out_buffer)
        return ImagePassOutcome(
            output=out_buffer.getvalue(), images_transformed=transformed, images_skipped=skipped
        )

    # -- PDF-14 (`meta get`/`meta set`), appended at the end of the class --- #

    def read_metadata(self, path: Path, *, password: Secret | None = None) -> MetadataFacts:
        """The `meta get` read (D2, D2.4)."""
        from pypdf.errors import PdfReadError, PyPdfError

        PdfReader = _reader_class()

        if not path.exists():
            raise NoInputError("no such file", path=str(path))
        if path.is_dir():
            raise UsageError("expected a PDF file, not a directory", path=str(path))

        try:
            reader = PdfReader(str(path))
        except PdfReadError as error:
            raise FailureError(f"could not read PDF: {error}", path=str(path)) from error
        except OSError as error:
            # PDF-26 §D3: already exit 1, now correctly CLASSIFIED -- an
            # unreadable source is `SourceUnreadableError`, not a generic
            # parse failure. The integer is unchanged.
            raise source_read_error(path, error) from error
        except ValueError as error:
            raise FailureError(f"could not read PDF: {error}", path=str(path)) from error

        if reader.is_encrypted:
            # The empty user password, tried once -- same convention as
            # `read_document_info` above.
            try:
                unlocked = bool(reader.decrypt(""))
            except Exception as error:
                logger = get_logger("adapters.pypdf")
                logger.debug("%s: decrypt('') raised %s", path, error)
                unlocked = False
            if not unlocked:
                _unlock_with_password(
                    reader,
                    password=password,
                    path=str(path),
                    message_no_password=(
                        "a user password is required to read this document's metadata; "
                        f"{PASSWORD_HINT}"
                    ),
                    message_wrong_password=(
                        "the supplied password did not unlock this document's metadata; "
                        f"{PASSWORD_HINT}"
                    ),
                )

        try:
            info = _info_report_dict(reader)
            xmp_fields, xmp_raw, xmp_warning = _xmp_report_fields(reader)
            chain = _xref_chain(reader)
            residual = _residual_surfaces(reader, chain)
            _refuse_a_wrong_report(reader)
        except PyPdfError as error:
            # After an object that is nested too deeply, pypdf takes the next look for a loop.
            reason = getattr(reader, "disordered", None) or error
            raise FailureError(f"could not read PDF: {reason}", path=str(path)) from error
        except (KeyError, TypeError, ValueError, OSError) as error:
            raise FailureError(f"could not read PDF: {error}", path=str(path)) from error

        return MetadataFacts(
            info=info,
            xmp=xmp_fields,
            xmp_raw=xmp_raw,
            residual_surfaces=residual,
            warnings=(
                *((xmp_warning,) if xmp_warning else ()),
                *((PRIOR_REVISIONS_ESTIMATED,) if chain.estimated else ()),
            ),
        )

    def write_metadata(
        self,
        data: bytes,
        *,
        sets: Mapping[str, str],
        clears: Sequence[str],
        clear_all: bool,
        password: Secret | None = None,
    ) -> MetadataWriteOutcome:
        """The `meta set` write (D2.2/D2.3)."""
        from pypdf import PdfWriter
        from pypdf.errors import PdfReadError, PyPdfError
        from pypdf.generic import DictionaryObject, NameObject, NullObject, TextStringObject

        PdfReader = _reader_class()

        try:
            reader = PdfReader(io.BytesIO(data))
        except PdfReadError as error:
            raise FailureError(f"could not read PDF: {error}") from error
        except (OSError, ValueError) as error:
            raise FailureError(f"could not read PDF: {error}") from error

        # Which secret actually unlocked the reader: the empty user password
        # wins when it works (the precedence `_true_metadata_packet` keeps).
        unlocked_by_empty = False
        if reader.is_encrypted:
            try:
                unlocked = bool(reader.decrypt(""))
            except Exception:
                unlocked = False
            unlocked_by_empty = unlocked
            if not unlocked:
                _unlock_with_password(
                    reader,
                    password=password,
                    path=None,
                    message_no_password=(
                        "a user password is required to write this document's metadata; "
                        f"{PASSWORD_HINT}"
                    ),
                    message_wrong_password=(
                        "the supplied password did not unlock this document's metadata; "
                        f"{PASSWORD_HINT}"
                    ),
                )

        # `clone_from=reader` -- not `writer.append(reader)` -- carries the
        # whole document and the XMP packet across verbatim, but not `/Info`.
        # PDF-190: pypdf 7 would clone the `/Info` object itself, and where a
        # page or a bookmark is that same object, the edits below would reach
        # it. So `/Info` is hidden from the clone, and the output gets a
        # dictionary of its own. Only the entries that stay are copied into it:
        # one that is replaced or cleared is not read, so it may be damaged.
        # D2.3's guarantee holds: a copied entry keeps its ORIGINAL PdfObject
        # type (verified: a `/Trapped` NameObject round-trips as a NameObject,
        # not the string `"/False"` the public `PdfWriter.metadata = value`
        # setter would produce via `create_string_object(str(value))`), and
        # every key this method does not name in `sets`/`clears` is copied.
        gone = {f"/{_alignment_row(field)[1]}" for field in (*sets, *clears)}
        try:
            source_info: Any = reader.trailer.get("/Info")
            source_info = None if source_info is None else source_info.get_object()
            has_info = isinstance(source_info, DictionaryObject)
            if has_info:
                del reader.trailer["/Info"]
            writer = PdfWriter(clone_from=reader)
            if has_info:
                own = DictionaryObject()
                writer._info_obj = writer._add_object(own)  # noqa: SLF001 -- see above
                order = () if clear_all else tuple(source_info)
                for key in gone:  # an entry that stays may lead back to `/Info`
                    source_info.pop(key, None)
                for key in order:  # one that is replaced keeps its place
                    own[key] = (
                        NullObject() if key in gone else source_info.raw_get(key).clone(writer)
                    )
        except AttributeError as error:  # a value may refer to itself
            raise FailureError("could not read PDF: " + _NOT_OPENED.format("")) from error
        except (PyPdfError, KeyError, RecursionError) as error:
            deep = isinstance(error, RecursionError) or isinstance(error.__cause__, RecursionError)
            raise FailureError(f"could not read PDF: {_TOO_DEEP if deep else error}") from error

        # PDF-107: presence is read from the SOURCE's catalogue without parsing it.
        # `writer.xmp_metadata` (the getter) parses the packet and raises on one
        # that is not well-formed XML, which turned `meta set` -- and even
        # `--clear-all`, whose job is to delete that packet -- into a raw
        # traceback. The writer's own `/Metadata` stream is left untouched here:
        # pypdf's `XmpInformation` setters mutate the stream they wrap IN PLACE,
        # so any edit runs over a detached copy (`_rewrite_xmp_packet`) and the
        # verified bytes are committed once, below.
        catalogue: Any = reader.trailer["/Root"].get_object()
        metadata_ref = catalogue.get("/Metadata")
        had_xmp = metadata_ref is not None
        xmp_left_unchanged: str | None = None

        # PDF-107 remediation (ledger `17add7b3e9`): on `/EncryptMetadata false`
        # pypdf's `/Metadata` bytes are garbage, so every packet decision below
        # runs over the TRUE bytes, and the writer's stream is overwritten with
        # them (`packet_out`, committed once at the single assignment site below)
        # even when the packet is preserved. `--clear-all` deletes the packet and
        # needs neither.
        true_packet: bytes | None = None
        if had_xmp and not clear_all and _encrypt_metadata_is_false(reader):
            true_packet = _true_metadata_packet(data, None if unlocked_by_empty else password)
        packet_out: bytes | None = true_packet

        # PDF-99: `PdfWriter(clone_from=reader)._info` is `None` -- not an empty
        # dictionary -- whenever the source has no usable `/Info`. Measured on
        # pypdf 6.19.0: a missing trailer entry and a dangling `/Info` reference
        # both reach it, and `writer.metadata` (the public getter, a COPY, so
        # useless as an edit target) is `None` for both, which makes it the
        # absence test. `/Info` is created through the public `add_metadata({})`
        # only when a set needs somewhere to write; a clear-only run on an absent
        # `/Info` has nothing to clear, so the `/Info` half is a no-op and the
        # XMP half still runs. The private `_info` below is read only when `/Info`
        # exists (or was just created), for the live dict edit PDF-14 D2.3 needs.
        info_absent = writer.metadata is None
        if info_absent and sets and not clear_all:
            writer.add_metadata({})
            info_absent = False

        if clear_all:
            # D2.3's documented, commented deviation: the public setter
            # cannot preserve non-string types AND cannot remove a key, so
            # the writer's own `/Info` dictionary is cleared directly.
            # `.clear()` leaves an EMPTY dictionary object rather than
            # removing `/Info` from the trailer entirely -- AC7 accepts
            # either ("empty/absent"), and an empty dictionary is the
            # behaviour `PdfWriter.metadata = None` itself already produces
            # elsewhere in this codebase's own conventions. When `/Info` is
            # ABSENT (PDF-99) it is left absent instead: creating an empty
            # `/Info` on a run whose purpose is to remove metadata would be
            # the wrong direction.
            if not info_absent:
                writer_info: Any = writer._info  # noqa: SLF001 -- see above; `Any` sidesteps
                # the stub's `DictionaryObject | None`; `info_absent` is the guard.
                writer_info.get_object().clear()
            writer.xmp_metadata = None
            wrote_xmp = had_xmp
        else:
            writer_info = None if info_absent else writer._info  # noqa: SLF001 -- see above
            info: Any = None if writer_info is None else writer_info.get_object()
            for field, value in sets.items():
                _, info_name, _xmp_attr = _alignment_row(field)
                info[NameObject("/" + info_name)] = TextStringObject(value)
            for field in clears:
                _, info_name, _xmp_attr = _alignment_row(field)
                key = NameObject("/" + info_name)
                if info is not None and key in info:
                    del info[key]
            wrote_xmp = False
            if metadata_ref is not None and (sets or clears):
                rewritten, xmp_left_unchanged = _rewrite_xmp_packet(
                    metadata_ref.get_object(), sets, clears, original=true_packet
                )
                if rewritten is not None:
                    packet_out = rewritten
                    wrote_xmp = True
            if packet_out is not None:
                try:
                    writer.xmp_metadata = packet_out
                except PdfReadError as error:
                    # PDF-190: pypdf cannot write back every encoding it reads, such as
                    # hex. The clone still holds the packet, except where pypdf decrypted
                    # it wrongly: there the true bytes must go back, so the run fails.
                    if true_packet is not None:
                        raise FailureError(f"could not read PDF: {error}") from error
                    wrote_xmp = False
                    xmp_left_unchanged = _XMP_NOT_WRITABLE

        _drop_unreachable(writer)
        out_buffer = io.BytesIO()
        writer.write(out_buffer)
        return MetadataWriteOutcome(
            output=out_buffer.getvalue(),
            wrote_xmp=wrote_xmp,
            xmp_left_unchanged=xmp_left_unchanged,
        )

    # -- PDF-14 (`watermark`/`stamp`), appended at the end of the class ---- #

    def composite_layer(
        self,
        writer: PypdfStructureWriter,
        *,
        layer: bytes,
        pages: Sequence[int],
        position: str,
    ) -> CompositeOutcome:
        """The `watermark`/`stamp`/`ocr` compositing primitive (D3/D4).

        `PDF-23` migration: *writer* is already-appended (the caller's own
        `new_writer()` + `append_pages()`, done BEFORE this is ever called),
        so every merge below lands on a page already attached to a
        `PdfWriter` -- `replace_contents`'s WRITER branch, which emits no
        `DeprecationWarning` (AC12), unlike the READER-attached shape this
        method used before B-092/B-097.
        """
        from pypdf.errors import PdfReadError, PyPdfError
        from pypdf.generic import DecodedStreamObject, IndirectObject, NameObject, NullObject

        PdfReader = _reader_class()

        try:
            layer_reader = PdfReader(io.BytesIO(layer))
            layer_page = layer_reader.pages[0]
            notes = _take_notes(layer_page)
            drawn = layer_page.indirect_reference.idnum  # type: ignore[union-attr]
        except (PdfReadError, IndexError, OSError, ValueError) as error:
            raise FailureError(f"could not read the composite layer: {error}") from error

        pdf_writer = writer._writer  # noqa: SLF001 -- same adapter's own
        # internal pair, mirroring `PypdfStructureWriter.append_pages` above.
        over = position == "overlay"

        # Design D4.1 -- the sharing predicate, a SNAPSHOT taken once before
        # any mutation below: the set of `/Contents` object numbers
        # referenced by MORE THAN ONE of the writer's own pages, from the
        # RAW (unresolved) entry -- `raw_get` never dereferences, which is
        # what makes the object's IDENTITY, not its content, the thing
        # compared. It decides only which pages are REPORTED as copied. A
        # direct `/Contents` ARRAY has no object number of its own and is
        # therefore never a member of this map, although its elements can be
        # shared (`B-661`). So the loop below copies every page's content.
        contents_refcount: dict[int, int] = {}
        for wpage in pdf_writer.pages:
            raw = wpage.raw_get("/Contents") if "/Contents" in wpage else None
            if isinstance(raw, IndirectObject):
                contents_refcount[raw.idnum] = contents_refcount.get(raw.idnum, 0) + 1
        shared_object_numbers = frozenset(
            number for number, count in contents_refcount.items() if count > 1
        )

        composited: list[int] = []
        added: tuple[str, ...] | None = None
        leading: set[int] = set()
        blank: list[int] = []
        copied: list[int] = []
        for number in pages:
            # PDF-190: pypdf decodes page content here, and refuses some of it (a size
            # or count limit). `merge_page` reads both pages, so it is inside the guard.
            try:
                page = pdf_writer.pages[number - 1]
                if added is None:  # before `_own_resources` takes out the ones that are null
                    added = _lists_of(layer_page)
                    leading = _leading_back(notes, drawn)
                _refuse_lost_lists(writer._sources[number - 1], f"page {number}", added)  # noqa: SLF001
                _own_resources(pdf_writer, page, layer_page, writer._copies)  # noqa: SLF001
                current_contents = page.get_contents()
                if current_contents is None:
                    blank.append(number)
                    # The entry may name an object that is no content at all, such as another
                    # page. `merge_page` would write over that object.
                    page.pop("/Contents", None)
                else:
                    raw = page.raw_get("/Contents")
                    if isinstance(raw, IndirectObject) and raw.idnum in shared_object_numbers:
                        copied.append(number)
                    # `merge_page` writes over the page's content object, and empties the ones
                    # in an array. Another page or a drawn form may use them, so every page
                    # gets a copy first; `_drop_unreachable` removes what is left unused.
                    fresh = DecodedStreamObject()
                    fresh.set_data(current_contents.get_data())
                    page[NameObject("/Contents")] = fresh  # `merge_page` registers the result
                # `get_contents()` re-derives a FRESH `ContentStream` from the
                # underlying object on every call (verified against pypdf
                # 6.19.0's own source) rather than caching a mutated one, which
                # is what makes reusing the SAME `layer_page` across every
                # selected page safe: `merge_page` never mutates its `page2`
                # argument, only `self`.
                # Lost resources read as null. pypdf 6 raised; pypdf 7 merges without them.
                for name, side in (f"page {number}", page), ("the page to be drawn", layer_page):
                    if "/Resources" in side and isinstance(side["/Resources"], NullObject):
                        raise FailureError(f"could not read PDF: {name} {_LOST_RESOURCES}")
                page.merge_page(layer_page, over=over)
                _draw_notes(pdf_writer, page, notes, drawn, leading)
            except PyPdfError as error:
                raise FailureError(f"could not read PDF: {error}") from error
            composited.append(number)
        return CompositeOutcome(
            pages_composited=tuple(composited),
            pages_copied=tuple(copied),
            blank_pages=tuple(blank),
        )


class PypdfOpenDocument:
    """D10 — one already-open document: page count, top-level outline.

    Opens its own file handle (never lets pypdf open the path itself) so the
    handle this class owns is closeable deterministically on ``__exit__``
    rather than left to pypdf's own lifecycle, which does not expose one.
    """

    def __init__(self, path: Path, *, password: Secret | None = None) -> None:
        self._path = path
        self._password = password
        self._handle: BinaryIO | None = None
        self._reader: PdfReader | None = None
        # PDF-116 D5: whether pypdf's construction-time empty-password attempt
        # unlocked an encrypted file, and the per-document true-XMP-packet cache.
        self._unlocked_by_empty = False
        self._xmp_cache: tuple[bytes | None] | None = None

    def __enter__(self) -> PypdfOpenDocument:
        from pypdf.errors import FileNotDecryptedError, PdfReadError

        PdfReader = _reader_class()

        if not self._path.exists():
            raise NoInputError("no such file", path=str(self._path))
        if self._path.is_dir():
            raise UsageError("expected a PDF file, not a directory", path=str(self._path))

        try:
            # PDF-26 §D3. This `open` sat OUTSIDE the try below -- three lines
            # above a clause that already caught `OSError` -- so a
            # `PermissionError` here walked out of the product as a raw
            # traceback and exited 1 as an UNHANDLED CRASH. That was `merge
            # <unreadable.pdf> <good.pdf>`'s "correct" exit code, and it is why
            # B-057's "merge already classifies this" was wrong.
            handle = open(self._path, "rb")  # closed in __exit__, kept for lazy page reads
        except OSError as error:
            raise source_read_error(self._path, error) from error
        try:
            reader = PdfReader(handle)
            # [B-078] pypdf raises FileNotDecryptedError LAZILY -- not at the
            # PdfReader() construction above, but on the first `.pages` access,
            # which every caller of this class reaches only through `page_count`
            # or `top_level_outline`, both outside the try this method used to
            # have. Forcing that first access HERE, inside the one guard this
            # class already has, is what makes AuthError fire in exactly ONE
            # place for every consumer (`merge`, `split`, `extract`, `delete`,
            # `rotate`, `reorder`, `rasterize`, `text`, `tables`, `compress
            # --pages`) instead of leaking an unhandled traceback past whichever
            # property happened to touch `.pages` first.
            len(reader.pages)
            # PDF-116 D5: pypdf auto-tries the empty password at construction, so
            # an encrypted file that got here was unlocked by it.
            self._unlocked_by_empty = bool(reader.is_encrypted)
        except FileNotDecryptedError as error:
            try:
                _unlock_with_password(
                    reader,
                    password=self._password,
                    path=str(self._path),
                    message_no_password=(
                        f"a password is required to open this document; {PASSWORD_HINT}"
                    ),
                    message_wrong_password=(
                        f"the supplied password did not unlock this document; {PASSWORD_HINT}"
                    ),
                )
            except AuthError as unlock_error:
                handle.close()
                raise unlock_error from error
            # PDF-176: the unlock succeeded, but the page tree behind it was
            # never read on this branch, so a damaged one surfaced later, raw,
            # in `page_count`. Force the first read here, inside a guard, so the
            # one seam serves every `open_document` consumer.
            try:
                len(reader.pages)
            except (PdfReadError, KeyError, TypeError, ValueError, OSError) as tree_error:
                handle.close()
                raise FailureError(
                    f"could not read PDF: {tree_error}", path=str(self._path)
                ) from tree_error
        except PdfReadError as error:
            handle.close()
            raise FailureError(f"could not read PDF: {error}", path=str(self._path)) from error
        except (OSError, ValueError) as error:
            handle.close()
            raise FailureError(f"could not read PDF: {error}", path=str(self._path)) from error
        self._reader = reader
        self._handle = handle
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self._reader = None
        if self._handle is not None:
            self._handle.close()
            self._handle = None

    @property
    def _open_reader(self) -> PdfReader:
        if self._reader is None:
            raise RuntimeError("PypdfOpenDocument is only valid inside its own with-block")
        return self._reader

    def _true_xmp_packet(self) -> bytes | None:
        """PDF-116 D5: the catalogue's XMP packet as stored, read at most once.

        ``None`` when ``/Metadata`` is absent or not a stream. On
        ``/EncryptMetadata false`` pypdf's bytes are wrong (ledger
        ``17add7b3e9``), so they come from PDF-107's pikepdf helper over the
        bytes behind the handle this object already holds (no second open).
        """
        if self._xmp_cache is not None:
            return self._xmp_cache[0]
        from pypdf.generic import StreamObject

        reader = self._open_reader
        packet: bytes | None
        catalogue: Any = reader.trailer["/Root"].get_object()
        stream: Any = catalogue.get("/Metadata")
        stream = None if stream is None else stream.get_object()
        if not isinstance(stream, StreamObject):
            packet = None
        elif _encrypt_metadata_is_false(reader):
            handle = self._handle
            if handle is None:
                raise RuntimeError("PypdfOpenDocument is only valid inside its own with-block")
            position = handle.tell()
            handle.seek(0)
            try:
                data = handle.read()
            finally:
                handle.seek(position)
            packet = _true_metadata_packet(
                data, None if self._unlocked_by_empty else self._password
            )
        else:
            packet = bytes(stream.get_data())
        self._xmp_cache = (packet,)
        return packet

    @property
    def page_count(self) -> int:
        return len(self._open_reader.pages)

    def pages_without_content_stream(self) -> tuple[int, ...]:
        """PDF-181: pypdf's own ``get_contents() is None`` condition (``/Contents``
        absent or null), without constructing a ``ContentStream`` -- so a non-stream
        ``/Contents`` yields no page here instead of raising.

        A ``/Contents`` whose reference chain pypdf cannot resolve (an indirect
        object whose body is itself a reference to null) raises ``AttributeError``
        inside pypdf's object cache. That page is NOT reported blank: the real run's
        own behaviour on it is a separate defect, and the preview must stay what it
        was before this method existed."""
        from pypdf.errors import PyPdfError
        from pypdf.generic import is_null_or_none

        blank: list[int] = []
        for number, page in enumerate(self._open_reader.pages, start=1):
            try:
                if "/Contents" not in page or is_null_or_none(page["/Contents"]):
                    blank.append(number)
            except AttributeError:
                continue
            except PyPdfError as error:
                # PDF-190: the real run copies every page, so it fails on this one too.
                raise FailureError(f"could not read PDF: {error}", path=str(self._path)) from error
        return tuple(blank)

    def top_level_outline(self) -> tuple[tuple[str, int], ...]:
        """1-based ``(title, destination page)`` pairs, top-level only.

        pypdf represents a nested (non-top-level) entry as a Python ``list``
        interleaved with the top-level entries in ``reader.outline`` — those
        are skipped here rather than descended into, which is what makes this
        "top-level only" rather than "every entry flattened." A document with
        no outline at all reports ``reader.outline == []``, which this
        iterates over trivially into an empty tuple — no special-casing.
        """
        from pypdf.errors import PdfReadError

        reader = self._open_reader
        try:
            outline = reader.outline
        except PdfReadError as error:  # PDF-190
            raise FailureError(f"could not read PDF: {error}", path=str(self._path)) from error
        entries: list[tuple[str, int]] = []
        for item in outline:
            if isinstance(item, list):
                continue
            resolved = self._resolved_outline_entry(reader, item)
            if resolved is not None:
                entries.append(resolved)
        return tuple(entries)

    @staticmethod
    def _resolved_outline_entry(reader: PdfReader, item: Any) -> tuple[str, int] | None:
        """One outline entry as ``(title, 1-based page)``, or ``None`` when it
        cannot be resolved -- a malformed single entry, not a bad document."""
        title = str(getattr(item, "title", "") or "")
        try:
            zero_based = reader.get_destination_page_number(item)
        except Exception:
            return None
        if zero_based is None:
            return None
        return title, zero_based + 1


class PypdfStructureWriter:
    """D10 — the write half: accumulate pages (and an outline), then serialize.

    Never chooses a destination path (D7) — :meth:`write` takes the stream
    ``AtomicWriter`` already opened.
    """

    def __init__(self, *, carry_metadata: bool = True) -> None:
        from pypdf import PdfWriter

        self._writer = PdfWriter()
        self._carry_metadata = carry_metadata
        self._donor: PypdfOpenDocument | None = None
        self._copies: dict[int, Any] = {}  # of resources: `_own_resources`
        self._sources: list[Any] = []  # each page of the output as its reader has it
        self._donor_pages: Sequence[int] = ()
        self._appended: list[PypdfOpenDocument] = []

    def append_pages(
        self, document: PypdfOpenDocument, page_numbers: Sequence[int], *, to_draw: bool = False
    ) -> None:
        from pypdf.errors import PdfReadError

        reader = document._open_reader  # same adapter's own internal pair
        if any(document is each for each in self._appended):
            # pypdf would use its copies again, which are made for the pages of the first call.
            raise ValueError("append all pages of a document in one call")
        self._appended.append(document)
        if self._donor is None:
            self._donor = document  # PDF-116 D2: the first document appended donates
            self._donor_pages = tuple(page_numbers)
        try:
            pages = [reader.pages[number - 1] for number in page_numbers]
            for page in pages if to_draw else ():
                _refuse_lost_lists(page, "the page to be drawn", _LISTS)
            with _only_pages(reader, page_numbers):
                for page in pages:
                    self._writer.add_page(page)
            self._sources.extend(pages)
        except PdfReadError as error:  # PDF-190: such as disordered offsets
            raise FailureError(f"could not read PDF: {error}", path=str(document._path)) from error

    def add_outline_entry(self, title: str, page_number: int) -> None:
        self._writer.add_outline_item(title=title, page_number=page_number - 1)

    def import_outline(self, document: PypdfOpenDocument, *, page_map: Mapping[int, int]) -> None:
        for title, source_page in document.top_level_outline():
            destination = page_map.get(source_page)
            if destination is None:
                continue  # dropped: not selected (Design §D3, `--bookmarks preserve`)
            self._writer.add_outline_item(title=title, page_number=destination - 1)

    def write(self, stream: IO[bytes]) -> None:
        from pypdf.errors import PdfReadError

        if self._carry_metadata and self._donor is not None:
            try:
                self._carry_donor_metadata(self._donor)
                carried_id = _donor_id_array(self._donor._open_reader)
            except PdfReadError as error:
                raise FailureError(
                    f"could not read PDF: {error}", path=str(self._donor._path)
                ) from error
            if carried_id is not None:
                setattr(self._writer, _file_ids_attr(self._writer), carried_id)  # PDF-183
        _drop_unreachable(self._writer)
        if self._carry_metadata and self._donor is not None:
            _finish_identifiers(self._writer)
        self._writer.write(stream)

    def _carry_donor_metadata(self, donor: PypdfOpenDocument) -> None:
        """PDF-116 D3: carry the donor's ``/Info`` and XMP packet, verbatim.

        ``/Info`` is an exact clone (``add_metadata`` stringifies names such as
        ``/Trapped /False``); an absent or dangling ``/Info`` leaves the output
        with none. The packet is installed as a fresh ``/Metadata`` stream, unparsed.
        """
        from pypdf.generic import (
            DecodedStreamObject,
            DictionaryObject,
            NameObject,
        )

        reader = donor._open_reader
        packet = donor._true_xmp_packet()
        writer = self._writer
        with _only_pages(reader, self._donor_pages, info=True):  # an entry can name a page too
            info = reader.trailer.get("/Info")
            info = None if info is None else info.get_object()
            if isinstance(info, DictionaryObject):
                writer._info = info.clone(writer)  # noqa: SLF001 -- PDF-116 D3 exact clone
            else:
                writer._info = None  # noqa: SLF001 -- PDF-116 D3: no /Info the source never had
        if packet is not None:
            stream = DecodedStreamObject()
            stream.set_data(packet)
            stream[NameObject("/Type")] = NameObject("/Metadata")
            stream[NameObject("/Subtype")] = NameObject("/XML")
            writer._root_object[NameObject("/Metadata")] = writer._add_object(stream)  # noqa: SLF001

    # -- PDF-08 (`rotate`), appended at the end of the class body ----------- #

    def set_rotation(self, index: int, degrees: int) -> None:
        """The port's rotation seam — stamp one already-appended page.

        The whole method: no arithmetic, no normalization, no reading of the
        current value. ``degrees`` arrives from ``ops/pages.py`` already
        absolute and already inside ``{0, 90, 180, 270}``, which is what keeps
        `rotate`'s rules unit-testable without an engine.

        ``add_page`` clones each page into this writer's own object store
        (verified: stamping ``self._writer.pages[i]`` leaves the source
        reader's page untouched), so this cannot reach back into the document
        being read — which is what makes ``--in-place`` safe here.

        The pypdf import stays function-local like every other one in this
        file: importing this module must cost nothing (`PLAN.md` §12 R-13).
        """
        from pypdf.generic import NameObject, NumberObject

        self._writer.pages[index][NameObject("/Rotate")] = NumberObject(degrees)


def _has_signature(acroform: Any, fields: Any) -> bool:
    """Presence only — ``/SigFlags`` or a field of type ``/Sig``.

    This product makes **no** claim about whether a signature is valid, whose it
    is, or what it covers (``PLAN.md`` §2 non-goals). Reporting presence is
    useful; reporting validity without a trust store would be a lie.
    """
    if acroform is None:
        return False
    if acroform.get("/SigFlags") is not None:
        return True
    if fields is None:
        return False
    for field in fields.get_object():
        if str(field.get_object().get("/FT", "")) == "/Sig":
            return True
    return False


def _xmp(reader: PdfReader) -> str | None:
    try:
        stream = reader.xmp_metadata
    # Malformed XMP is not a malformed document -- but its text is still the
    # packet `info` reports (PDF-155 D4); None only for no packet / unreadable.
    except Exception:
        present, data = _metadata_stream_bytes(reader)
        return data.decode("utf-8", errors="replace") if present and data is not None else None
    if stream is None:
        return None
    raw = getattr(stream, "stream", None)
    if raw is None:
        return None
    data = raw.get_data()
    return data.decode("utf-8", errors="replace") if isinstance(data, bytes) else str(data)


# --------------------------------------------------------------------------- #
# PDF-107 -- the namespace-correct, verified XMP rewrite `meta set` commits.
# --------------------------------------------------------------------------- #

_RDF_NAMESPACE: Final[str] = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
_XMLNS_NAMESPACE: Final[str] = "http://www.w3.org/2000/xmlns/"

#: Three of the reasons a packet is PRESERVED rather than rewritten. Fixed strings,
#: never document content (message hygiene); `ops/metadata.py` renders them.
_XMP_NOT_WELL_FORMED: Final[str] = "the XMP packet is not well-formed XML"
_XMP_NON_EMPTY_ABOUT: Final[str] = "the XMP packet describes a non-empty rdf:about"
_XMP_UNVERIFIED: Final[str] = "rewriting the XMP packet did not verify"
#: PDF-190 -- the fourth, for a packet stored in an encoding pypdf only reads.
_XMP_NOT_WRITABLE: Final[str] = "the XMP packet is stored in an encoding that cannot be rewritten"

#: PDF-155 D3 -- the READ side's two fixed warnings (no document content).
_XMP_FIELDS_NOT_REPORTED: Final[str] = "XMP packet present but its fields are not reported"
W_XMP_NOT_WELL_FORMED: Final[str] = (
    f"{_XMP_FIELDS_NOT_REPORTED}: {_XMP_NOT_WELL_FORMED} (--xmp shows the raw packet)"
)
W_XMP_UNREADABLE: Final[str] = f"{_XMP_FIELDS_NOT_REPORTED}: the XMP packet could not be read"

#: PDF-158 D3 -- the one warning for an incomplete `/Prev` walk. Constant ASCII:
#: no path, no document-derived bytes, so nothing to escape or redact.
PRIOR_REVISIONS_ESTIMATED: Final[str] = (
    "prior_revisions may be too high: the file's cross-reference chain (/Prev) is cyclic "
    "or broken, so earlier revisions were counted from its startxref keywords"
)


def _xmp_over(data: bytes) -> Any:
    """An ``XmpInformation`` over a DETACHED copy of *data*. pypdf's setters
    mutate the stream they wrap in place, so wrapping the writer's live
    ``/Metadata`` stream would make "leave the packet unchanged" impossible."""
    from pypdf.generic import StreamObject
    from pypdf.xmp import XmpInformation

    stream = StreamObject()
    stream.set_data(data)
    return XmpInformation(stream)


def _serialize_xmp(xmp: Any) -> bytes:
    """The candidate packet bytes, from the DOM pypdf already parsed (no ``xml.*``
    import: the DOM is reached through the nodes pypdf hands back)."""
    document = xmp.rdf_root.ownerDocument
    data: bytes = document.toxml(encoding="utf-8")
    return data


def _descriptions(xmp: Any) -> list[Any]:
    return list(xmp.rdf_root.getElementsByTagNameNS(_RDF_NAMESPACE, "Description"))


def _remove_everywhere(xmp: Any, namespace: str, local: str) -> None:
    """D1 step 1: remove ``{namespace}local`` from EVERY ``rdf:Description``, in
    element form and attribute form. pypdf's own setters remove it from the
    first ``about=""`` Description only, which leaves a duplicate (or, for a
    clear, the value) behind on a packet that spreads properties over several."""
    for description in _descriptions(xmp):
        for child in list(description.childNodes):
            if (
                child.nodeType == child.ELEMENT_NODE
                and child.namespaceURI == namespace
                and child.localName == local
            ):
                description.removeChild(child)
        if description.hasAttributeNS(namespace, local):
            description.removeAttributeNS(namespace, local)


def _prefix_is_bound(element: Any) -> bool:
    """Whether *element*'s prefix is bound, in scope, to its own namespace URI."""
    declaration = f"xmlns:{element.prefix}"
    node = element
    while node is not None and node.nodeType == node.ELEMENT_NODE:
        if node.hasAttribute(declaration):
            return bool(node.getAttribute(declaration) == element.namespaceURI)
        node = node.parentNode
    return False


def _bind_unbound_prefixes(xmp: Any) -> None:
    """D1 step 3: declare ``xmlns:<prefix>`` ON each element whose prefix is not
    bound to its own namespace in scope -- the pikepdf layout. Element-local, so
    no existing binding is ever re-bound; on a packet that already binds its
    prefixes this adds nothing and the bytes stay as pypdf wrote them."""
    for element in xmp.rdf_root.ownerDocument.getElementsByTagName("*"):
        if element.prefix in (None, "xml", "xmlns") or element.namespaceURI is None:
            continue
        if not _prefix_is_bound(element):
            element.setAttributeNS(
                _XMLNS_NAMESPACE, f"xmlns:{element.prefix}", element.namespaceURI
            )


def _read_xmp_field(xmp: Any, attr: str) -> Any:
    """One aligned property, or ``None`` when pypdf's own getter raises (a date
    it cannot parse): the same posture as ``_xmp_report_fields``."""
    try:
        return getattr(xmp, attr)
    except Exception:
        return None


def _xmp_shape(field: str, value: str) -> Any:
    """The value a setter must read back as, in its ``_ALIGNMENT`` shape."""
    if field in ("title", "subject"):
        return {"x-default": value}
    if field == "author":
        return [value]
    return value


def _edit_and_verify(
    original: bytes, sets: Mapping[str, str], clears: Sequence[str]
) -> bytes | None:
    """D1 + D2: edit a detached copy, then re-parse the serialized candidate with
    a FRESH ``XmpInformation`` (the parser ``meta get`` uses). ``None`` when the
    candidate does not say exactly what was asked and nothing else changed."""
    working = _xmp_over(original)
    before = {field: _read_xmp_field(working, attr) for field, _name, attr in _ALIGNMENT}
    for field, value in [*sets.items(), *((field, None) for field in clears)]:
        _, _, attr = _alignment_row(field)
        namespace, local = _xmp_property(attr)
        _remove_everywhere(working, namespace, local)
        _set_xmp_field(working, attr, field, value)
    _bind_unbound_prefixes(working)
    candidate = _serialize_xmp(working)

    fresh = _xmp_over(candidate)
    for field, _name, attr in _ALIGNMENT:
        after = _read_xmp_field(fresh, attr)
        if field in sets:
            ok = after == _xmp_shape(field, sets[field])
        elif field in clears:
            ok = not after
        else:
            ok = after == before[field]
        if not ok:
            return None
    return candidate


def _xmp_property(attr: str) -> tuple[str, str]:
    """``(namespace URI, local name)`` of the XMP property an ``XmpInformation``
    attribute reads -- the settable rows of ``_ALIGNMENT``, and nothing else."""
    from pypdf.xmp import DC_NAMESPACE, PDF_NAMESPACE, XMP_NAMESPACE

    return {
        "dc_title": (DC_NAMESPACE, "title"),
        "dc_creator": (DC_NAMESPACE, "creator"),
        "dc_description": (DC_NAMESPACE, "description"),
        "pdf_keywords": (PDF_NAMESPACE, "Keywords"),
        "xmp_creator_tool": (XMP_NAMESPACE, "CreatorTool"),
        "pdf_producer": (PDF_NAMESPACE, "Producer"),
    }[attr]


def _encrypt_metadata_is_false(reader: PdfReader) -> bool:
    """Whether *reader* is encrypted with ``/EncryptMetadata false`` -- the one
    shape on which pypdf's view of ``/Metadata`` is wrong (ledger ``17add7b3e9``).

    The spec says the catalogue's ``/Metadata`` stream is then stored in
    PLAINTEXT, but pypdf ignores the flag and runs its cipher over it, handing
    back garbage that has the right length. RC4-128 (`encrypt --legacy`) always
    writes the flag; AES with ``metadata=False`` does too. ``/EncryptMetadata
    true`` (the AES default) is decrypted correctly by pypdf and does not come
    through here."""
    if not reader.is_encrypted:
        return False
    try:
        encrypt: Any = reader.trailer["/Encrypt"].get_object()
        flag = encrypt.get("/EncryptMetadata")
    except Exception:
        return False
    return flag is not None and getattr(flag, "value", flag) is False


def _true_metadata_packet(data: bytes, password: Secret | None) -> bytes:
    """The decoded ``/Root /Metadata`` bytes exactly as stored, read through
    pikepdf (qpdf honours ``/EncryptMetadata``). Measured byte-exact against the
    stored stream for RC4-128 and for AES-256 R=6 with ``metadata=False``.

    *password* is the secret that unlocked the document: ``None`` means the empty
    user password did (it is tried first everywhere in this module).

    Fails closed: a document whose true packet cannot be read is refused rather
    than written with pypdf's mis-decrypted bytes, and the message is a fixed
    string (message hygiene)."""
    import pikepdf

    refusal = (
        "could not read this document's XMP packet (it is encrypted with "
        "/EncryptMetadata false); nothing was written"
    )
    try:
        # ONE open (X-980): the empty-then-supplied precedence is decided by the
        # caller (which knows what unlocked pypdf), not by a retry here.
        pdf = pikepdf.open(
            io.BytesIO(data),
            password="" if password is None else password.reveal(),
        )
        with pdf:
            stream = pdf.Root.get("/Metadata")
            if stream is None or not isinstance(stream, pikepdf.Stream):
                raise FailureError(refusal)
            return bytes(stream.read_bytes())
    except FailureError:
        raise
    except Exception as error:
        raise FailureError(refusal) from error


def _rewrite_xmp_packet(
    metadata: Any,
    sets: Mapping[str, str],
    clears: Sequence[str],
    *,
    original: bytes | None = None,
) -> tuple[bytes | None, str | None]:
    """D2/D3: ``(verified bytes, None)``, or ``(None, reason)`` when the packet
    must be preserved byte-for-byte (P1 unparseable, P2 non-empty ``rdf:about``,
    P3 the rewrite did not verify). Never raises for a packet's content.

    *original* is the packet's TRUE bytes when the caller had to read them around
    pypdf (``/EncryptMetadata false``); otherwise pypdf's own view is the packet."""
    try:
        if original is None:
            original = metadata.get_data()
        probe = _xmp_over(original)
    except Exception:
        return None, _XMP_NOT_WELL_FORMED
    if any(d.getAttributeNS(_RDF_NAMESPACE, "about") != "" for d in _descriptions(probe)):
        return None, _XMP_NON_EMPTY_ABOUT
    try:
        candidate = _edit_and_verify(original, sets, clears)
    except Exception:
        return None, _XMP_UNVERIFIED
    if candidate is None:
        return None, _XMP_UNVERIFIED
    return candidate, None


def _should_skip_image(image_file: ImageFile) -> bool:
    """D-12.2's skip rule: an alpha channel, bilevel, or a filter chain that
    is not decode-safe to re-encode as JPEG without losing information.

    Checked from the image's own XObject filters, never guessed from the
    file extension or the container -- the same "sniff the object, not the
    name" discipline `compose`'s own eligibility table already applies.
    """
    pil_image = image_file.image
    if pil_image is None:
        return True
    if pil_image.mode in ("RGBA", "LA", "PA") or "transparency" in pil_image.info:
        return True
    if pil_image.mode == "1":
        return True
    reference = image_file.indirect_reference
    if reference is None:  # pragma: no cover - never inline on a PdfWriter's own page
        return True
    xobject = reference.get_object()
    return any(name in _UNENCODABLE_FILTERS for name in _filter_names(xobject))


def _read_page_images(page: PageObject) -> list[ImageFile]:
    """``list(page.images)``, with each image read under its own size limit.

    Both broad guards hold only that read, listing and then decoding.
    ``_image_buffer_limit`` is ours, so it stays outside them.
    """
    from pypdf import apply_configuration

    try:
        keys = page.images.keys()
        # One iterator: indexing `page.images` walks the resources again each time.
        images = iter(page.images)
    except Exception as error:
        raise _read_failure(error) from error
    found: list[ImageFile] = []
    for key in keys:
        limit = _image_buffer_limit(page, key)
        try:
            with apply_configuration(image_maximum_buffer_size=limit):
                found.append(next(images))
        except Exception as error:
            raise _read_failure(error) from error
    return found


def _read_failure(error: Exception) -> FailureError:
    detail = str(error) or type(error).__name__
    return FailureError(f"could not read PDF: {detail}")


def _image_buffer_limit(page: PageObject, key: str | list[str]) -> int:
    """The pypdf size limit to read the image at ``key`` under.

    `_IMAGE_BUFFER_LIMIT`, unless the image or one of its soft masks declares
    more raw samples than pypdf's default limit. pypdf allocates those from the
    declared size, before it looks at the data, so a file of a few hundred bytes
    could ask for gigabytes. Such an image keeps the default, and pypdf refuses it.
    """
    from pypdf import get_configuration

    default = get_configuration().image_maximum_buffer_size
    names = [key] if isinstance(key, str) else key
    if names[0].startswith("~"):  # inline: pypdf has already read it
        return default
    image: Any = page
    for name in names:
        image = image["/Resources"]["/XObject"][name]
    seen: set[int] = set()
    while isinstance(image, dict) and id(image) not in seen:
        seen.add(id(image))
        filters = _resolved(image, "/Filter")
        last = filters[-1] if isinstance(filters, list) and filters else filters
        if not isinstance(last, str) or last not in _PILLOW_FILTERS:
            width, height = _resolved(image, "/Width"), _resolved(image, "/Height")
            if not isinstance(width, int) or not isinstance(height, int):
                return default
            if width * height * _raw_samples_per_pixel(image) > default:
                return default
        image = _resolved(image, "/SMask")
    return _IMAGE_BUFFER_LIMIT


def _resolved(entries: Any, key: str, default: Any = None) -> Any:
    """``entries[key]``: unlike pypdf's ``get``, it follows an indirect reference."""
    return entries[key] if key in entries else default


def _raw_samples_per_pixel(image: Any) -> int:
    """How many samples pypdf reads for one pixel of raw data.

    This follows pypdf's own steps, odd ones included: too low a count lets a small
    file allocate gigabytes. Where the comments say *raw*, pypdf does not follow a
    reference, so neither may this.
    """
    space = _resolved(image, "/ColorSpace")
    if isinstance(space, list) and len(space) == 1:
        space = space[0].get_object()
    bits = image.get("/BitsPerComponent", 8)  # raw
    if isinstance(bits, (int, float)) and bits < 8:
        return 3 if bits in (2, 4) and space == "/DeviceRGB" else 1
    count = image.get("/Colors", 1)  # raw; no valid image has it, but pypdf reads it
    for _ in range(_COLOR_SPACE_DEPTH):
        if not isinstance(space, list) or not space:
            break
        family = space[0]  # raw: pypdf sees a name behind a reference only as "/Cal..."
        name = family.get_object()
        if family == "/Indexed":
            return 1
        if not isinstance(name, str) or len(space) < _COLOR_SPACE_ITEMS.get(family, 1):
            return 4  # malformed: pypdf reports it
        if family == "/ICCBased":
            profile = space[1].get_object()
            if not isinstance(profile, dict):
                return 4
            count = _resolved(profile, "/N", count)
            space = profile.get("/Alternate")  # raw
            break
        if family == "/Separation":
            space = space[2].get_object()
        elif family == "/DeviceN":
            inks, space = space[1], space[2].get_object()  # raw
            if not isinstance(inks, list):
                return 4
            count = len(inks)
            if count == 1 and space == "/DeviceCMYK":
                return 1
        elif name.startswith("/Cal"):
            space = "/Device" + name[4:]
        else:
            space = None
    if isinstance(space, str) and space in _DEVICE_SAMPLES:
        return _DEVICE_SAMPLES[space]
    return _COUNTED_SAMPLES.get(count, 4) if isinstance(count, (int, float)) else 4


def _filter_names(xobject: Any) -> tuple[str, ...]:
    """`/Filter` normalized to a tuple of names -- a single `Name` or an
    `ArrayObject` of them (pypdf's own generic types, not pikepdf's)."""
    filt = xobject.get("/Filter")
    if filt is None:
        return ()
    if isinstance(filt, list):
        return tuple(str(entry) for entry in filt)
    return (str(filt),)


#: The module-level singleton the port resolves to. A singleton rather than the
#: module itself so ``mypy --strict`` structurally checks it against the
#: ``StructureEngine`` Protocol at the seam in ``ports/structure.py``.
ADAPTER: Final[PypdfStructureAdapter] = PypdfStructureAdapter()
