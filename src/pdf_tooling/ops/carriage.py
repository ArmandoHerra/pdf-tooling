"""PDF-108 -- say what a write drops: encryption and document metadata.

A PDF-writing verb that rebuilds or rewrites its operand does not always
carry everything the operand held. Thirteen verbs write a **plaintext**
output from an encrypted input. Since PDF-116 the nine page-rebuild verbs carry
the document's ``/Info`` and XMP packet (``merge``: the first input's only), so
what is still dropped is encryption, ``merge``'s later inputs' metadata, and the parts
of the document around its pages, such as attached files, bookmarks and the form
(PDF-196). This module is the DESCRIPTIVE half only: every such write says what it dropped,
in the existing ``warnings`` array and on stderr, and ``--dry-run`` says the
same thing word for word. Whether the product should carry or refuse is a
separate, normative decision this module does not make.

One central seam, three parts -- never one edit per verb (PDF-37's lesson):

* **Facts** (:func:`record`). A credential-free read of each source, taken at
  the PDF-37 per-source password seam *before* its early returns, first read
  wins -- which is what pins the pre-image under ``--in-place``. The read
  method takes no password at all, so this seam can never become a second
  consumer of the secret.
* **Declarations** (:data:`CARRIAGE`). What each verb carries, as data keyed
  by the verb name the envelope spells. A verb absent from the table is
  treated as dropping everything: a warning seam that fails toward silence is
  the defect this closes.
* **Application** (:func:`amend`). One function, installed by the CLI wrapper
  as the result hook ``output.emit_result`` applies, composing the warnings.

Import discipline (the verb registry walks imports statically): this
module must not reach ``safety.atomic`` (every verb would become mutating) or
``ports.ocr``/``ports.office`` (the engine-blind set would move).
"""

from __future__ import annotations

import dataclasses
import logging
from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from pdf_tooling.errors import DecryptedOutputRefusedError, PdfToolingError
from pdf_tooling.models import OperationResult
from pdf_tooling.ops.carriage_decl import (
    _UNDECLARED,
    CARRIAGE,
    Carriage,
    Drop,
    requires_decrypted_output_opt_in,
    undeclared,
)
from pdf_tooling.ops.pagerange import is_valid_spec
from pdf_tooling.ports.structure import CarriageFacts, DocumentPart, require_encryption
from pdf_tooling.safety.paths import canonical, classify_operand, read_source_bytes
from pdf_tooling.safety.writer_warnings import writer_warnings

__all__ = [
    "CARRIAGE",
    "Carriage",
    "Drop",
    "amend",
    "carriage_warnings",
    "close_ledger",
    "dropped_info",
    "merge_writer_warnings",
    "open_ledger",
    "publish_writer_warnings",
    "record",
    "record_kept_bookmarks",
    "record_pages",
    "record_sources",
    "refuse_decrypted_output",
    "split_operand",
    "undeclared",
]

_LOG = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Facts: the run-scoped ledger.
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class _Ledger:
    """One run's facts, keyed by canonical path, plus how each source was SPELLED.

    The spelling map exists so :func:`amend` (which runs after the write) can
    match an item's published ``input`` to its source by string, without a
    single further filesystem call: canonicalising at emit time would add
    metadata operations AFTER the work is done, which the read-seam sweep reads
    as a race window that no longer matters.
    """

    facts: dict[Path, CarriageFacts] = field(default_factory=dict)
    spelled: dict[str, Path] = field(default_factory=dict)
    #: A declared secondary source (``stamp --from``) as typed, so that :func:`amend`
    #: can name it (:func:`source_warnings`). It is not an item's ``input``.
    secondary: list[str] = field(default_factory=list)
    #: PDF-196: the pages a run writes, if the operation said so, and the bookmarks it
    #: keeps. A source that is not in ``pages`` has all its pages written.
    pages: dict[Path, set[int]] = field(default_factory=dict)
    bookmarks: dict[Path, set[int]] = field(default_factory=dict)


#: ``None`` outside a CLI invocation, so a direct ``ops`` call records nothing
#: and its result is unchanged.
_LEDGER: ContextVar[_Ledger | None] = ContextVar("pdf108_ledger", default=None)


def open_ledger() -> Token[_Ledger | None]:
    """Begin a run: an empty ledger. Pair with :func:`close_ledger`."""
    return _LEDGER.set(_Ledger())


def close_ledger(token: Token[_Ledger | None]) -> None:
    _LEDGER.reset(token)


def record(source: Path) -> None:
    """Record *source*'s carriage facts once, credential-free, first read wins.

    Called as the FIRST statement of the two PDF-37 per-source seams, so it
    runs before either returns early and before any write: the fact captured
    is the pre-image even under ``--in-place``. It never resolves or reads a
    password, and it never raises -- a non-PDF or damaged operand records
    no facts and the verb's own error path owns it. If the verb can read it all the
    same, :func:`amend` says that it was not checked (PDF-196).
    """
    ledger = _LEDGER.get()
    if ledger is None:
        return
    try:
        # The key derivation is INSIDE the try: `canonical` can raise on a source
        # it cannot key (an unknown `~user`, an embedded NUL), and a seam that
        # claims to never raise must hold that on every path, not on the read alone.
        key = canonical(source)
        if key in ledger.facts:
            ledger.spelled.setdefault(str(source), key)
            return
        # First, so that a source with a spelling and no facts is one that could not be read.
        ledger.spelled.setdefault(str(source), key)
        ledger.facts[key] = require_encryption().read_carriage_facts(read_source_bytes(source))
    except Exception as error:  # noqa: BLE001 - this seam must never raise
        _LOG.debug("carriage: no fact recorded for a source: %s", type(error).__name__)


def _add(kept: dict[Path, set[int]], ledger: _Ledger, source: Path, items: Iterable[int]) -> None:
    key = ledger.spelled.get(str(source))
    if key is not None:
        kept.setdefault(key, set()).update(items)


def record_pages(source: Path, numbers: Iterable[int]) -> None:
    """Say which 1-based pages of *source* the run writes, or would write (PDF-196).

    For an operation that can leave pages out. Two calls for one source add up.
    """
    if (ledger := _LEDGER.get()) is not None:
        _add(ledger.pages, ledger, source, numbers)


def record_kept_bookmarks(source: Path, places: Iterable[int]) -> None:
    """Say which bookmarks of *source* the output has, by their place in the top level."""
    if (ledger := _LEDGER.get()) is not None:
        _add(ledger.bookmarks, ledger, source, places)


# --------------------------------------------------------------------------- #
# Composition: declarations + facts -> warnings.
# --------------------------------------------------------------------------- #


def dropped_info(facts: CarriageFacts) -> bool:
    """Whether a source holds any ``/Info`` content a dropping write would lose."""
    return bool(facts.info_keys)


def _drops(dimension: Drop, first: bool) -> bool:
    """``DROPS``, or ``FIRST`` for a source that is not the run's first (PDF-116 D6)."""
    return dimension is Drop.DROPS or (dimension is Drop.FIRST and not first)


def encryption_warning(
    verb: str, label: str, facts: CarriageFacts, *, in_place: bool = False
) -> tuple[str, ...]:
    """W-ENC for one source: the one text, shared by positional and secondary sources."""
    if CARRIAGE.get(verb, _UNDECLARED).encryption is not Drop.DROPS or not facts.encrypted:
        return ()
    text = f"{label}: input is encrypted; {verb} writes its output unencrypted"
    if in_place:
        text += " (--in-place: the encrypted input is replaced)"
    return (text,)


def carriage_warnings(
    verb: str,
    label: str,
    facts: CarriageFacts,
    *,
    in_place: bool = False,
    first: bool = True,
    pages: Collection[int] | None = None,
    kept_bookmarks: int = 0,
    mixed_up: bool = False,
) -> tuple[str, ...]:
    """The warnings for one source of one *verb*, in D2's exact (tense-neutral) text.

    *label* is the operand exactly as the item publishes it. W-ENC comes
    before W-META; at most one of each. A ``FIRST`` dimension counts as carried
    when *first* and as dropped otherwise. *pages* are the pages that are written,
    ``None`` for all, and *kept_bookmarks* counts for a ``PARTLY`` dimension.
    *mixed_up* is whether :func:`_mixed_up` has this source.
    """
    declared = CARRIAGE.get(verb, _UNDECLARED)
    out: list[str] = list(encryption_warning(verb, label, facts, in_place=in_place))

    metadata = [
        (name, held)
        for name, dimension, held in (
            ("document /Info", declared.info, dropped_info(facts)),
            ("XMP metadata packet", declared.xmp, bool(facts.has_xmp)),
        )
        if _drops(dimension, first)
    ]
    if not facts.readable or facts.parts is None:
        names = [name for name, held in metadata if held or not facts.readable]
        if facts.readable and names:
            out.append(_lost(label, verb, names))
            names = []
        lost = [part for part in DocumentPart if declared.parts[part] is Drop.DROPS]
        if lost:
            names += [_short(part) for part in lost[:4]]  # the first four are enough
            names.append("other document-level content")
        if names:
            out.append(_not_checked(label, verb, facts, names))
        return tuple(out)
    parts = [name for name, held in metadata if held]
    for part in DocumentPart:
        if mixed_up and part is DocumentPart.LINKS:
            parts.append(_LINKS_MIXED_UP)
        elif part in facts.parts and (parts or part not in _QUIET):
            text = _dropped_part(part, declared.parts[part], facts, pages, kept_bookmarks)
            if text is not None:
                parts.append(text)
    if parts:
        out.append(_lost(label, verb, parts))
    return tuple(out)


def source_warnings(verb: str, label: str, facts: CarriageFacts) -> tuple[str, ...]:
    """The warnings for a declared secondary source (``stamp --from``).

    Only the drawing of its page is wanted, so attachments, bookmarks and so on are not
    missed. Its layer settings are: without them a hidden layer in the drawing can show.
    """
    out = list(encryption_warning(verb, label, facts))
    layers = DocumentPart.LAYERS
    if not facts.readable or facts.parts is None:
        out.append(_not_checked(label, verb, facts, [_short(layers)]))
    elif layers in facts.parts:
        out.append(_lost(label, verb, [layers.value]))
    return tuple(out)


def _lost(label: str, verb: str, names: Sequence[str]) -> str:
    return f"{label}: {verb} does not carry the input's {_listed(names)} to its output"


def _not_checked(label: str, verb: str, facts: CarriageFacts, names: Sequence[str]) -> str:
    locked = facts.encrypted and not facts.readable
    why = "needs a password to read" if locked else "could not be read fully"
    return (
        f"{label}: {verb} does not carry an input's {_listed(names)} to its output; "
        f"this input {why}, so whether it has any was not checked"
    )


def _short(part: DocumentPart) -> str:
    """The words for *part*, without what is in brackets."""
    return part.partition(" (")[0]


#: A source that the verb could read and :func:`record` could not (PDF-196).
_UNREAD: Final = CarriageFacts(
    encrypted=False, readable=False, info_keys=None, producer=None, has_xmp=None
)

#: Named only next to something else that is dropped.
_QUIET: Final = frozenset({DocumentPart.OPENING, DocumentPart.VIEW})


#: Other words for :attr:`DocumentPart.LINKS`.
_LINKS_NOT_CHECKED: Final = "link names (not all links could be checked)"
_LINKS_MIXED_UP: Final = "link names (links that use them can lead to a page of another input)"


def _written(numbers: frozenset[int], pages: Collection[int] | None) -> bool:
    """Whether one of the pages *numbers* is written; *pages* as in the above."""
    return bool(numbers) if pages is None else not numbers.isdisjoint(pages)


def _mixed_up(ledger: _Ledger, sources: Iterable[Path]) -> set[Path]:
    """Of the *sources* of one output, those whose links can lead to a page of another.

    If links of several sources use the same name, the output has it once: from the first
    source with a link that keeps it, or from a later one if that page is left out. A
    source that is given in parts loses it too, if the page is in another part.
    """
    users: dict[bytes, list[Path]] = {}
    times = Counter(sources)
    for source in times:
        if (facts := ledger.facts.get(source)) is not None:
            for name, use in facts.link_names.items():
                if _written(use.pages, ledger.pages.get(source)):
                    users.setdefault(name, []).append(source)
    found: set[Path] = set()
    for name, using in users.items():
        for source in using if len(using) > 1 else ():
            facts, pages = ledger.facts[source], ledger.pages.get(source)
            if _written(facts.link_names[name].kept_pages, pages):
                whole = times[source] == 1 and (pages is None or len(pages) == facts.page_count)
                found.update(other for other in using if not whole or other != source)
                break
    return found


def _dropped_part(
    part: DocumentPart,
    declared: Drop,
    facts: CarriageFacts,
    pages: Collection[int] | None,
    kept_bookmarks: int,
) -> str | None:
    """How the warning names *part*, or ``None`` if the run does not drop it."""
    if declared not in (Drop.DROPS, Drop.PARTLY):
        return None
    if declared is Drop.PARTLY and kept_bookmarks:
        if facts.bookmark_count is None:
            return "other bookmarks"
        lost = facts.bookmark_count - kept_bookmarks
        return _counted(lost, "other bookmark") if lost > 0 else None
    if part is DocumentPart.LINKS:
        if facts.link_pages is None:
            return _LINKS_NOT_CHECKED
        return part.value if _written(facts.link_pages, pages) else None
    if part is DocumentPart.FILES and facts.file_count is not None:
        return _counted(facts.file_count, "attached file")
    return part.value


def _counted(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")


def _listed(names: Sequence[str]) -> str:
    return " and ".join(filter(None, (", ".join(names[:-1]), names[-1])))


def _source_key(ledger: _Ledger, raw: str) -> Path | None:
    """The ledger key for an item's published ``input``, or ``None``.

    By recorded spelling first (no filesystem call), then by canonical path as
    a defence for a verb that publishes a different spelling of its operand.
    The one declared grammar lives here: ``merge``'s ``path:range`` operand
    spelling. ``ops.merge.split_input_spec`` cannot be imported (``merge``
    reaches the write chokepoint, which would make every verb mutating), so
    this applies the same last-colon rule over the page-range module's own
    ``is_valid_spec``; a test pins the two splitters to agree.
    """
    candidates = [raw]
    path_text, selection = split_operand(raw)
    if selection is not None:
        candidates.append(path_text)
    for text in candidates:
        key = ledger.spelled.get(text)
        if key is not None:
            return key
    for text in candidates:
        key = canonical(text)
        # The second: a source that could not be read has a spelling and no facts.
        if key in ledger.facts or key in ledger.spelled.values():
            return key
    return None


def split_operand(raw: str) -> tuple[str, str | None]:
    """``merge``'s ``path:range`` split: the LAST colon, taken only when the
    text after it is a syntactically valid page-range spec."""
    last = raw.rfind(":")
    if last == -1:
        return raw, None
    tail = raw[last + 1 :]
    if not tail or not is_valid_spec(tail):
        return raw, None
    return raw[:last], tail


def merge_writer_warnings(existing: Sequence[str]) -> list[str]:
    """PDF-156 (X-1209): *existing* unchanged, then each recorded writer warning
    not already present, in record order. Dedupe key: the exact string.

    Existing entries are never removed, reordered or deduplicated among
    themselves; the key is the message as printed, never a canonicalized path.
    """
    merged = list(existing)
    present = set(merged)
    for message in writer_warnings():
        if message not in present:
            present.add(message)
            merged.append(message)
    return merged


def publish_writer_warnings(result: OperationResult) -> OperationResult:
    """The envelope-only publisher: append the run's recorded ``AtomicWriter``
    warnings to ``result.warnings``. Returns *result* itself when nothing is added."""
    merged = merge_writer_warnings(result.warnings)
    if len(merged) == len(result.warnings):
        return result
    return dataclasses.replace(result, warnings=tuple(merged))


def amend(result: OperationResult) -> OperationResult:
    """Append this run's carriage warnings to *result* (the ``emit_result`` hook).

    Only items that wrote, or in a dry run would write, count (``ok`` with an
    output); a refused or failed item contributes nothing. One warning per
    source however many outputs it fed.
    """
    ledger = _LEDGER.get()
    if ledger is None or not ledger.spelled:
        return result
    seen: set[Path] = set()
    extra: list[str] = []
    # `merge` publishes one item per argv input, in order (all ok or none), so
    # the first item's source is the donor whose metadata was carried.
    first_key = _source_key(ledger, result.items[0].input) if result.items else None
    merged: dict[str, list[Path]] = {}
    for item in result.items:
        if item.ok is True and item.output is not None:
            if (key := _source_key(ledger, item.input)) is not None:
                merged.setdefault(item.output, []).append(key)
    mixed_up = {source for sources in merged.values() for source in _mixed_up(ledger, sources)}
    for item in result.items:
        output = item.output
        if item.ok is not True or output is None:
            continue
        key = _source_key(ledger, item.input)
        if key is None or key in seen:
            continue
        seen.add(key)
        extra.extend(
            carriage_warnings(
                result.verb,
                item.input,
                ledger.facts.get(key, _UNREAD),
                in_place=output == item.input,
                first=key == first_key,
                pages=ledger.pages.get(key),
                kept_bookmarks=len(ledger.bookmarks.get(key, ())),
                mixed_up=key in mixed_up,
            )
        )
    if any(item.ok is True and item.output is not None for item in result.items):
        # A declared secondary source (`stamp --from`) is never an item's input,
        # so it is named here, once, only when the run wrote or would write.
        for text in ledger.secondary:
            key = ledger.spelled.get(text)
            if key is None or key in seen:
                continue
            seen.add(key)
            extra.extend(source_warnings(result.verb, text, ledger.facts.get(key, _UNREAD)))
    if not extra:
        return result
    return dataclasses.replace(result, warnings=(*result.warnings, *extra))


# --------------------------------------------------------------------------- #
# Refusal: PDF-115's normative half (OR-26 / X-1001).
# --------------------------------------------------------------------------- #


def record_sources(verb: str, sources: Iterable[str]) -> None:
    """Remember a declared secondary source (``stamp --from``) for :func:`amend`.

    With ``--allow-decrypted-output`` the refusal gate does not run, so nothing
    else would read its facts and the README's "the warning still says so" would
    be false for it. Without the option the gate has read them already (PDF-196
    needs them then too). This reuses :func:`record` (the one read, first read
    wins, credential-free), so there is no second read.
    """
    ledger = _LEDGER.get()
    if ledger is None or not requires_decrypted_output_opt_in(verb):
        return
    for text in sources:
        path_text, _ = split_operand(text)
        try:
            classify_operand(path_text)
        except PdfToolingError:
            continue
        record(Path(path_text))
        if str(Path(path_text)) in ledger.spelled:
            ledger.secondary.append(str(Path(path_text)))


def refuse_decrypted_output(verb: str, operands: Iterable[str]) -> None:
    """Refuse a decrypted output from an encrypted input, before anything is written.

    Called ONCE per run by the CLI wrapper, before the verb body. Credential-free
    (it never touches a password), and it adds no read of its own: the only read
    is :func:`record`'s, first-read-wins, which the verb's own seam then hits.
    Every operand is pre-checked with the existing :func:`classify_operand`
    ladder and a rejected one is skipped -- the verb's own ladder answers for it
    exactly as before -- so a FIFO or device is never opened here (PDF-107's lesson).

    Raises:
        DecryptedOutputRefusedError: Exit 5, naming EVERY encrypted operand as typed.
    """
    if not requires_decrypted_output_opt_in(verb):
        return
    ledger = _LEDGER.get()
    refused: list[str] = []
    first_path: str | None = None
    for text in operands:
        path_text, _ = split_operand(text)
        try:
            classify_operand(path_text)
        except PdfToolingError:
            continue
        source = Path(path_text)
        record(source)
        # By recorded SPELLING, so this adds no filesystem call of its own.
        key = None if ledger is None else ledger.spelled.get(str(source))
        facts = None if ledger is None or key is None else ledger.facts.get(key)
        if facts is not None and facts.encrypted:
            refused.append(text)
            if first_path is None:
                first_path = path_text
    if not refused:
        return
    count = len(refused)
    noun = "input is" if count == 1 else "inputs are"
    raise DecryptedOutputRefusedError(
        f"{verb} writes its output unencrypted, and {count} {noun} encrypted: "
        f"{', '.join(refused)}. Nothing was written. "
        "Pass --allow-decrypted-output to write a decrypted output anyway.",
        path=first_path,
    )
