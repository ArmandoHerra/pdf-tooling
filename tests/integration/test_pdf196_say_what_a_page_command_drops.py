"""PDF-196 -- a page command names the parts of a document that its output lacks.

THE DEFECT. Nine commands build a new document around the pages of the input. They
dropped attached files, bookmarks, the form, tags and more, and exited 0 without a word.

HOW THE TABLE IS TESTED. The file here has every part. Each command that writes a PDF runs
on it, and `parts_of` reads its output without the product's code. A cell of the
declaration table has to say "drops" exactly if the output lacks the part.

The commands run in this process, which takes milliseconds each. The word list of the
warning is spelled out here and not imported: a test that takes its expectation from the
code cannot fail.
"""

from __future__ import annotations

import io
import itertools
import json
import os
import re
import signal
import sys
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any, Final, NamedTuple

import pikepdf
import pypdfium2 as pdfium  # type: ignore[import-untyped]
import pytest
from pikepdf import Array, Dictionary, Name, String

from pdf_tooling.adapters import pikepdf_structure
from pdf_tooling.adapters.pikepdf_structure import PikepdfStructureAdapter
from pdf_tooling.ops import carriage
from pdf_tooling.ops.carriage import CARRIAGE, Drop
from pdf_tooling.ports import structure
from pdf_tooling.ports.structure import CarriageFacts

#: From pikepdf: the form buttons here are in no form, which does not matter to their links.
pytestmark = pytest.mark.filterwarnings("ignore:This document has 1 form widget")

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]

#: Every part, as the warning words it when a file has two attached files.
WORDS: Final[dict[str, str]] = {
    "FILES": "2 attached files",
    "BOOKMARKS": "bookmarks",
    "FORM": "form (filled-in values can be lost or no longer shown)",
    "TAGS": "tags",
    "LANGUAGE": "document language",
    "LABELS": "page labels",
    "SCRIPTS": "document scripts",
    "INTENTS": "output intents",
    "LAYERS": "layer settings (a hidden layer can become visible)",
    "LINKS": "link names (links that use them lead nowhere)",
    "OTHER": "other document-level entries",
    "OPENING": "opening page",
    "VIEW": "view settings",
}
QUIET: Final[tuple[str, ...]] = ("OPENING", "VIEW")
LOUD: Final[tuple[str, ...]] = tuple(part for part in WORDS if part not in QUIET)

#: The commands, by the name the envelope gives them. `{s}` is the input, `{p}` a plain file.
PAGE_COMMANDS: Final[dict[str, str]] = {
    "rotate": "{s} --pages 1 --angle 90",
    "extract": "{s} --pages all",
    "delete": "{s} --pages 3",
    "reorder": "{s} --pages 2",
    "split": "{s} --ranges 1-2,3",
    "merge": "{s} {p}",
    "watermark": "{s} --text X",
    "stamp": "{s} --from {p}",
    "ocr": "{s} --skip-text-pages",
}
OTHERS: Final[dict[str, str]] = {
    "compress": "{s}",
    "repair": "{s}",
    "linearize": "{s}",
    "meta set": "{s} --subject x",
    "encrypt": "{s} --owner-password-file {pw}",
    "decrypt": "{locked} --password-file {pw}",
}


# --------------------------------------------------------------------------- #
# The files
# --------------------------------------------------------------------------- #


def write_pdf(path: Path, parts: Iterable[str], *, own: str = "", files: int = 2) -> Path:
    """Three pages, and *parts*. *own* goes into every name and text an author can choose."""
    parts = set(parts)
    pdf = pikepdf.new()
    root = pdf.Root
    new = pdf.make_indirect
    font = new(Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica))
    pages = []
    for number in range(3):
        page = pdf.add_blank_page(page_size=(300, 300)).obj
        page.Resources = Dictionary(Font=Dictionary(F=font))
        page.Contents = pdf.make_stream(b"BT /F 18 Tf 40 200 Td (Page%d) Tj ET" % (number + 1))
        page.Annots = Array()
        pages.append(page)
    names = Dictionary()
    if "FILES" in parts:
        tree = Array()
        for number in range(files):
            content = pdf.make_stream(b"attached", Type=Name.EmbeddedFile)
            name = String(f"{own}{number}.txt")
            spec = new(Dictionary(Type=Name.Filespec, F=name, EF=Dictionary(F=content)))
            tree.extend([name, spec])
        names.EmbeddedFiles = Dictionary(Names=tree)
    if "BOOKMARKS" in parts:
        top = new(Dictionary(Type=Name.Outlines, Count=3))
        one, two, below = (
            new(Dictionary(Title=String(own + title), Dest=Array([pages[page], Name.Fit])))
            for title, page in (("One", 0), ("Two", 1), ("Below", 1))
        )
        one.Parent, two.Parent, below.Parent = top, top, two
        one.Next, two.Prev, two.First, two.Last, two.Count = two, one, below, below, 1
        top.First, top.Last = one, two
        root.Outlines = top
    if "FORM" in parts:
        field = new(
            Dictionary(
                Type=Name.Annot,
                Subtype=Name.Widget,
                FT=Name.Tx,
                T=String(own + "field"),
                Rect=Array([72, 100, 172, 120]),
                P=pages[0],
            )
        )
        pages[0].Annots.append(field)
        root.AcroForm = Dictionary(Fields=Array([field]))
    if "TAGS" in parts:
        root.StructTreeRoot = new(Dictionary(Type=Name.StructTreeRoot))
        root.StructTreeRoot.K = new(
            Dictionary(S=Name.P, P=root.StructTreeRoot, Pg=pages[0], Alt=String(own + "alt"))
        )
        root.MarkInfo = Dictionary(Marked=True)
    if "LANGUAGE" in parts:
        root.Lang = String(own or "en")
    if "LABELS" in parts:
        root.PageLabels = Dictionary(Nums=Array([0, Dictionary(S=Name.r, P=String(own))]))
    if "SCRIPTS" in parts:
        script = Dictionary(S=Name.JavaScript, JS=String("1;"))
        names.JavaScript = Dictionary(Names=Array([String(own + "script"), script]))
    if "INTENTS" in parts:
        root.OutputIntents = Array([Dictionary(S=Name.GTS_PDFA1, Info=String(own))])
    if "LAYERS" in parts:
        layer = new(Dictionary(Type=Name.OCG, Name=String(own + "layer")))
        shown = Dictionary(Order=Array([layer]), OFF=Array([layer]))
        root.OCProperties = Dictionary(OCGs=Array([layer]), D=shown)
    if "LINKS" in parts:
        target = Name("/" + own + "older")
        root.Dests = Dictionary()
        root.Dests[target] = Array([pages[1], Name.Fit])
        pages[0].Annots.append(link(target))
    if "OTHER" in parts:
        root["/" + own + "Entry"] = Dictionary(Private=1)
    if "OPENING" in parts:
        root.OpenAction = Array([pages[1], Name.Fit])
    if "VIEW" in parts:
        root.PageMode = Name.UseOutlines
    if names:
        root.Names = names
    if own:
        pdf.docinfo["/Title"] = pdf.docinfo["/Producer"] = own
    pdf.save(path)
    return path


def link(target: Any) -> Any:
    where = Array([10, 10, 60, 30])
    return Dictionary(Type=Name.Annot, Subtype=Name.Link, Rect=where, Dest=target)


def titles(pdf: pikepdf.Pdf) -> set[str]:
    """The titles of all bookmarks."""
    found, waiting = set(), [pdf.Root.get("/Outlines", Dictionary()).get("/First")]
    while waiting:
        if (entry := waiting.pop()) is not None:
            found.add(str(entry.Title))
            waiting += [entry.get("/Next"), entry.get("/First")]
    return found


def parts_of(path: Path, password: str = "") -> set[str]:
    """The parts of the file from `write_pdf` that *path* still has."""
    with pikepdf.open(path, password=password) as pdf:
        root = pdf.Root
        names = root.get("/Names", Dictionary())
        links = [note.Dest for page in pdf.pages for note in page.obj.Annots if "/Dest" in note]
        has = {
            "FILES": "/EmbeddedFiles" in names,
            "BOOKMARKS": titles(pdf) >= {"One", "Two", "Below"},
            "FORM": "/AcroForm" in root,
            "TAGS": "/StructTreeRoot" in root,
            "LANGUAGE": "/Lang" in root,
            "LABELS": "/PageLabels" in root,
            "SCRIPTS": "/JavaScript" in names,
            "INTENTS": "/OutputIntents" in root,
            "LAYERS": "/OCProperties" in root,
            "LINKS": any(
                isinstance(target, Array) or str(target) in root.get("/Dests", Dictionary())
                for target in links
            ),
            "OTHER": "/Entry" in root,
            "OPENING": "/OpenAction" in root,
            "VIEW": "/PageMode" in root,
        }
    return {part for part, there in has.items() if there}


class Files(NamedTuple):
    everything: Path
    nothing: Path
    locked: Path
    password: Path
    scan: Path
    """A page without words."""


@pytest.fixture(scope="module")
def files(tmp_path_factory: pytest.TempPathFactory) -> Files:
    root = tmp_path_factory.mktemp("pdf196")
    everything = write_pdf(root / "everything.pdf", WORDS)
    nothing = write_pdf(root / "nothing.pdf", ())
    locked, password = root / "locked.pdf", root / "pw"
    with pikepdf.open(everything) as pdf:
        pdf.save(locked, encryption=pikepdf.Encryption(user="secret", owner="secret"))
    password.write_text("secret\n")
    password.chmod(0o600)
    assert parts_of(everything) == set(WORDS)
    assert parts_of(nothing) == set()
    scan = root / "scan.pdf"
    scan.write_bytes(raw_pdf("/Lang(en)"))
    return Files(everything, nothing, locked, password, scan)


# --------------------------------------------------------------------------- #
# Running a command in this process
# --------------------------------------------------------------------------- #


class Run(NamedTuple):
    code: int
    warnings: list[str]
    stderr: list[str]
    envelope: dict[str, Any]
    all_output: str
    """All of stdout and stderr, not only the warning lines."""


Command = Callable[..., Run]


@pytest.fixture
def run(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    files: Files,
    tmp_path: Path,
) -> Iterator[Command]:
    from pdf_tooling.cli.common import reset_error_format
    from pdf_tooling.cli.main import main

    out, parts = tmp_path / "out.pdf", tmp_path / "parts"

    def once(name: str, line: str, source: Path, *more: str, force: bool = True) -> Run:
        words = {"s": source, "p": files.nothing, "locked": files.locked, "scan": files.scan}
        words["pw"] = files.password
        argv = [*name.split(), *(word.format(**words) for word in line.split()), *more]
        if "--in-place" not in more:
            argv += ["--out-dir", str(parts)] if name == "split" else ["-O", str(out)]
        argv += ["-f", "-y"] if force else []
        monkeypatch.setattr(sys, "argv", ["pdftooling", *argv, "-o", "json"])
        reset_error_format()
        capsys.readouterr()
        with pytest.raises(SystemExit) as ended:
            main()
        stdout, stderr = capsys.readouterr()
        envelope = json.loads(stdout)
        lines = [text for text in stderr.splitlines() if text.startswith("warning: ")]
        code, warned = int(ended.value.code or 0), envelope.get("warnings", [])
        return Run(code, warned, lines, envelope, stdout + stderr)

    yield once


def listed(parts: Iterable[str]) -> str:
    words = [WORDS[part] for part in WORDS if part in set(parts)]
    return " and ".join(filter(None, [", ".join(words[:-1]), words[-1]]))


def line(source: Path | str, command: str, what: str) -> str:
    return f"{source}: {command} does not carry the input's {what} to its output"


# --------------------------------------------------------------------------- #
# The table is true
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", [*PAGE_COMMANDS, *OTHERS])
def test_a_cell_says_drops_exactly_if_the_output_lacks_the_part(
    name: str, run: Command, files: Files, tmp_path: Path
) -> None:
    template = {**PAGE_COMMANDS, **OTHERS}[name]
    assert run(name, template, files.everything).code == 0
    written = [tmp_path / "out.pdf", *(tmp_path / "parts").glob("*.pdf")]
    kept = set.union(*(parts_of(path) for path in written if path.exists()))
    cells = CARRIAGE[name].parts
    assert set(cells) == set(structure.DocumentPart)
    says_lost = {part.name for part, cell in cells.items() if cell in (Drop.DROPS, Drop.PARTLY)}
    assert says_lost == set(WORDS) - kept


def test_these_are_all_the_commands_that_write_a_pdf_from_a_pdf() -> None:
    writers = {name for name, row in CARRIAGE.items() if row.encryption is not Drop.NA}
    assert writers == {*PAGE_COMMANDS, *OTHERS}
    for name, row in CARRIAGE.items():
        assert (name in writers) == (Drop.NA not in row.parts.values())


# --------------------------------------------------------------------------- #
# The line
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", [*PAGE_COMMANDS, *OTHERS])
def test_one_line_names_all_that_a_run_drops_and_the_preview_says_the_same(
    name: str, run: Command, files: Files
) -> None:
    template = {**PAGE_COMMANDS, **OTHERS}[name]
    wanted = [line(files.everything, name, listed(WORDS))] if name in PAGE_COMMANDS else []
    for more in ((), ("--dry-run",)):
        seen = run(name, template, files.everything, *more)
        assert (seen.code, seen.warnings) == (0, wanted), more
        assert seen.stderr == [f"warning: {text}" for text in wanted], more
        plain = run(name, template, files.nothing, *more)
        if name != "decrypt":  # which always gets the locked file
            assert (plain.code, plain.warnings, plain.stderr) == (0, [], []), more


@pytest.mark.parametrize("part", WORDS)
def test_a_part_is_named_for_a_file_that_has_only_that(
    part: str, run: Command, tmp_path: Path
) -> None:
    source = write_pdf(tmp_path / "one.pdf", [part])
    wanted = [line(source, "rotate", WORDS[part])] if part in LOUD else []
    assert run("rotate", PAGE_COMMANDS["rotate"], source).warnings == wanted
    if part in QUIET:
        write_pdf(source, [part, "LANGUAGE"])
        named = [line(source, "rotate", listed([part, "LANGUAGE"]))]
        assert run("rotate", PAGE_COMMANDS["rotate"], source).warnings == named


def write_filled_in(path: Path, *, above: bool) -> Path:
    """A text field with a value. Its box, drawn black, is the same object or one below it."""
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 200)).obj
    black = pdf.make_stream(
        b"0 g 0 0 100 40 re f",
        Type=Name.XObject,
        Subtype=Name.Form,
        BBox=Array([0, 0, 100, 40]),
    )
    field = pdf.make_indirect(Dictionary(FT=Name.Tx, T=String("amount"), V=String("1234567")))
    box = pdf.make_indirect(Dictionary(Parent=field)) if above else field
    if above:
        field.Kids = Array([box])
    box.Type, box.Subtype, box.P, box.F = Name.Annot, Name.Widget, page, 4
    box.Rect, box.AP = Array([50, 80, 150, 120]), Dictionary(N=black)
    page.Annots = Array([box])
    pdf.Root.AcroForm = Dictionary(Fields=Array([field]))
    pdf.save(path)
    return path


def name_value_and_look(path: Path) -> tuple[bool, bool, bool]:
    """Are the name and the value anywhere in the file, and does pdfium draw the box?"""
    plain = io.BytesIO()
    with pikepdf.open(path) as pdf:
        pdf.save(
            plain,
            compress_streams=False,
            object_stream_mode=pikepdf.ObjectStreamMode.disable,
            stream_decode_level=pikepdf.StreamDecodeLevel.generalized,
        )
    document = pdfium.PdfDocument(path)
    try:
        document.init_forms()  # without it pdfium never draws a field
        colour = document[0].render().to_pil().convert("L").getpixel((100, 100))
    finally:
        document.close()
    return b"(amount)" in plain.getvalue(), b"(1234567)" in plain.getvalue(), colour == 0


def test_a_filled_in_value_can_be_lost_or_no_longer_shown(run: Command, tmp_path: Path) -> None:
    """The words on a form are true for both kinds of field.

    `B-698` will keep the fields and make this test fail. The words have to change with it.
    """
    for above, after in ((True, (False, False, False)), (False, (True, True, False))):
        source = write_filled_in(tmp_path / "in.pdf", above=above)
        assert name_value_and_look(source) == (True, True, True), above
        seen = run("extract", PAGE_COMMANDS["extract"], source)
        assert name_value_and_look(tmp_path / "out.pdf") == after, above
        assert seen.warnings == [line(source, "extract", WORDS["FORM"])], above


def test_a_command_that_is_not_in_the_table_warns_about_everything(files: Files) -> None:
    facts = PikepdfStructureAdapter().read_carriage_facts(files.everything.read_bytes())
    assert carriage.carriage_warnings("new", "x.pdf", facts) == (
        line("x.pdf", "new", listed(WORDS)),
    )


def test_the_line_joins_the_one_on_info_and_xmp() -> None:
    facts = CarriageFacts(
        encrypted=False,
        readable=True,
        info_keys=frozenset({"/Title"}),
        producer=None,
        has_xmp=True,
        parts=frozenset({structure.DocumentPart.FILES, structure.DocumentPart.VIEW}),
        file_count=1,
    )
    what = "document /Info, XMP metadata packet, 1 attached file and view settings"
    got = carriage.carriage_warnings("merge", "x.pdf", facts, first=False)
    assert got == (line("x.pdf", "merge", what),)


# --------------------------------------------------------------------------- #
# Empty entries and default values
# --------------------------------------------------------------------------- #

NO_PARTS: Final[dict[str, str]] = {
    "names": "/Names<<>>",
    "files": "/Names<</EmbeddedFiles<</Names[]>>/JavaScript<</Kids[<</Names[]>>]>>>>",
    "a name without a file": "/Names<</EmbeddedFiles<</Names[(a) null]>>>>",
    "bookmarks": "/Outlines<</Type/Outlines/Count 0>>",
    "form": "/AcroForm<</Fields[]/DA(/F 0 Tf)>>",
    "tags": "/StructTreeRoot<</Type/StructTreeRoot/K[]>>",
    "language": "/Lang()",
    "labels 1, 2, 3": "/PageLabels<</Nums[0<</S/D>>]>>",
    "scripts": "/AA<<>>",
    "intents": "/OutputIntents[]",
    "layers": "/OCProperties<</OCGs[]/D<<>>>>",
    "names no link uses": "/Dests<</a[3 0 R/Fit]>>",
    "other": "/PieceInfo<<>>/NeedsRendering false",
    "opening": "/OpenAction[3 0 R/XYZ null null 0]",
    "view": "/PageMode/UseNone/PageLayout/SinglePage/ViewerPreferences<</FitWindow false>>",
}


def raw_pdf(catalog: str = "", *objects: str, annots: str = "[]") -> bytes:
    """One page. The first of *objects* is 4 0 R."""
    body = [
        f"<</Type/Catalog/Pages 2 0 R{catalog}>>",
        "<</Type/Pages/Count 1/Kids[3 0 R]>>",
        f"<</Type/Page/Parent 2 0 R/MediaBox[0 0 99 99]/Annots {annots}>>",
        *objects,
    ]
    out, places = bytearray(b"%PDF-1.7\n"), []
    for number, content in enumerate(body, start=1):
        places.append(len(out))
        out += f"{number} 0 obj\n{content}\nendobj\n".encode("latin-1")
    table = "".join(f"{place:010} 00000 n \n" for place in places)
    size = len(body) + 1
    end = f"trailer\n<</Size {size}/Root 1 0 R>>\nstartxref\n{len(out)}\n%%EOF\n"
    return bytes(out) + f"xref\n0 {size}\n0000000000 65535 f \n{table}{end}".encode()


def facts_of(data: bytes) -> CarriageFacts:
    return PikepdfStructureAdapter().read_carriage_facts(data)


def parts_in(data: bytes) -> frozenset[structure.DocumentPart]:
    parts = facts_of(data).parts
    assert parts is not None
    return parts


def test_an_empty_entry_or_a_default_value_is_not_named() -> None:
    for name, catalog in NO_PARTS.items():
        assert parts_in(raw_pdf(catalog + "/Extensions<</A 1>>")) == frozenset(), name


def test_the_other_places_of_a_part_are_read_too() -> None:
    script = "<</S/JavaScript/JS(1;)>>"
    for catalog, part in {
        f"/OpenAction{script}": structure.DocumentPart.SCRIPTS,
        f"/AA<</WC{script}>>": structure.DocumentPart.SCRIPTS,
        "/AF[<</F(a)>>]": structure.DocumentPart.FILES,
        "/AcroForm<</Fields[]/XFA[(a)(b)]>>": structure.DocumentPart.FORM,
        "/PageLabels<</Nums[0<</S/D/St 5>>]>>": structure.DocumentPart.LABELS,
        "/OpenAction<</S/Named/N/Print>>": structure.DocumentPart.OTHER,
        "/Names<</Renditions<</Names[(a)<</A 1>>]>>>>": structure.DocumentPart.OTHER,
        f"/OpenAction<</S/GoTo/D[3 0 R/Fit]/Next{script}>>": structure.DocumentPart.OTHER,
        "/OpenAction<</S/GoTo/D[3 0 R/Fit]>>": structure.DocumentPart.OPENING,
        "/ViewerPreferences<</DisplayDocTitle true>>": structure.DocumentPart.VIEW,
    }.items():
        assert parts_in(raw_pdf(catalog)) == {part}, catalog
    with pikepdf.new() as pdf:
        # the top of page 1, 2
        for place, parts in enumerate((set(), {structure.DocumentPart.OPENING})):
            pdf.add_blank_page()
            pdf.Root.OpenAction = Array([pdf.pages[place].obj, Name.XYZ, None, None, 0])
            pdf.save(out := io.BytesIO())
            assert parts_in(out.getvalue()) == parts
    both = "/AF[4 0 R]/Names<</EmbeddedFiles<</Names[(a) 4 0 R]>>>>"
    assert facts_of(raw_pdf(both, "<</F(a)>>")).file_count == 1


# --------------------------------------------------------------------------- #
# Links by name: only on pages that are written
# --------------------------------------------------------------------------- #


#: The commands that can leave a page out: arguments, pages with page 1, pages without it.
PICK_PAGES: Final[dict[str, tuple[str, str, str]]] = {
    "extract": ("{s} --pages %s", "1-2", "2-3"),
    "delete": ("{s} --pages %s", "3", "1"),
    "split": ("{s} --ranges %s", "2,1", "2,3"),
    "merge": ("{p} {s}:%s", "1", "2-3"),
}


@pytest.mark.parametrize("command", PICK_PAGES)
def test_link_names_count_only_for_a_page_that_is_written(
    command: str, run: Command, tmp_path: Path
) -> None:
    template, with_page_1, without = PICK_PAGES[command]
    source = write_pdf(tmp_path / "links.pdf", ["LINKS"])
    for pages, wanted in ((with_page_1, True), (without, False)):
        for more in ((), ("--dry-run",)):
            seen = run(command, template % pages, source, *more)
            label = f"{source}:{pages}" if command == "merge" else source
            expected = [line(label, command, WORDS["LINKS"])] if wanted else []
            assert (seen.code, seen.warnings) == (0, expected), (pages, more)


def test_which_links_by_name_the_page_commands_break(run: Command, tmp_path: Path) -> None:
    """With a /Dests dictionary, the names of the name tree are lost as well."""
    dests, tree = "/Dests<</a[3 0 R/Fit]>>", "/Names<</Dests<</Names[(b)[3 0 R/Fit]]>>>>"
    source = tmp_path / "in.pdf"
    cases = [(dests, "/missing", False)]
    for name in ("/a", "(b)"):
        works = {dests: name == "/a", tree: name == "(b)", dests + tree: True}
        cases += [(catalog, name, there and catalog != tree) for catalog, there in works.items()]
    targets = ("/Dest{}", "/A<</S/GoTo/D{}>>")
    for (catalog, name, breaks), form in itertools.product(cases, targets):
        target = form.format(name)
        note = f"<</Type/Annot/Subtype/Link/Rect[1 1 9 9]{target}>>"
        source.write_bytes(raw_pdf(catalog, note, annots="[4 0 R]"))
        seen = run("rotate", PAGE_COMMANDS["rotate"], source)
        expected = [line(source, "rotate", WORDS["LINKS"])] if breaks else []
        assert seen.warnings == expected, (catalog, target)
        with pikepdf.open(tmp_path / "out.pdf") as pdf:
            names = pdf.Root.get("/Names", Dictionary()).get("/Dests", Dictionary())
            assert (b"b" in map(bytes, names.get("/Names", ())[::2])) == (
                catalog == tree and name == "(b)"
            )


GO: Final[str] = "<</S/GoTo/D(a)>>"
#: Links to the name `a`, as an entry of their page.
PLAIN: Final[dict[str, str]] = {
    "/Dest": "/Annots[<</Subtype/Link/Dest(a)>>]",
    "/A": f"/Annots[<</Subtype/Link/A{GO}>>]",
}
#: Links for which the page commands do not keep the name.
NOT_PLAIN: Final[dict[str, str]] = {
    "form button": f"/Annots[<</Subtype/Widget/FT/Btn/A{GO}>>]",
    "/Next": f"/Annots[<</Subtype/Link/A<</S/URI/URI(x)/Next{GO}>>>>]",
    "/Next in a list": f"/Annots[<</Subtype/Link/A<</S/URI/Next[<</S/URI/Next{GO}>>]>>>>]",
    "/AA of a note": f"/Annots[<</Subtype/Link/AA<</U{GO}>>>>]",
    "/AA of a page": f"/AA<</O{GO}>>",
    "/Dest next to a web address": "/Annots[<</Subtype/Link/Dest(a)/A<</S/URI/URI(x)>>>>]",
}


def write_links(
    path: Path,
    entry: str,
    *,
    number: int = 1,
    name: bytes = b"a",
    stores: str = "tree",
    pages: int = 3,
) -> Path:
    """*entry* on page *number*, and *name* for page 2, in the name tree, /Dests, or both."""
    with pikepdf.new() as pdf:
        for _ in range(pages):
            pdf.add_blank_page(page_size=(99, 99))
        target = Array([pdf.pages[1].obj, Name.Fit])
        if "tree" in stores:
            names = Array([pikepdf.Object.parse(b"<%s>" % name.hex().encode()), target])
            pdf.Root.Names = Dictionary(Dests=Dictionary(Names=names))
        if "older" in stores:
            pdf.Root.Dests = Dictionary({f"/{name.decode()}": target})
        if "empty" in stores:
            pdf.Root.Dests = Dictionary()
        for key, value in pikepdf.Object.parse(f"<<{entry}>>".encode()).items():
            pdf.pages[number - 1].obj[key] = value
        pdf.save(path)
    return path


def names_in(path: Path) -> list[bytes]:
    with pikepdf.open(path) as pdf:
        names = pdf.Root.get("/Names", Dictionary()).get("/Dests", Dictionary())
        return [bytes(name) for name in names.get("/Names", [])[::2]]


def test_a_name_is_kept_only_for_a_plain_link(run: Command, tmp_path: Path) -> None:
    for (what, entry), stores in itertools.product(
        (PLAIN | NOT_PLAIN).items(), ("tree", "tree older", "tree empty")
    ):
        source = write_links(tmp_path / "in.pdf", entry, stores=stores)
        kept = what in PLAIN and stores == "tree"
        for more in (("--dry-run",), ()):
            seen = run("rotate", PAGE_COMMANDS["rotate"], source, *more)
            expected = [] if kept else [line(source, "rotate", WORDS["LINKS"])]
            assert seen.warnings == expected, (what, stores)
        assert names_in(tmp_path / "out.pdf") == ([b"a"] if kept else []), (what, stores)


def test_a_name_has_to_have_the_same_bytes_in_the_output(run: Command, tmp_path: Path) -> None:
    for name, after in {
        b"\xe9\x8d": [b"\xe9\x8d"],
        b"\xfe\xff\x4e\x2d": [b"\xfe\xff\x4e\x2d"],
        b"\xfe\xff\x00a": [b"a"],  # UTF-16 that does not need it is written in another way
        b"\x9f\xff\x01": [],  # no text
        b"a\x00": [b"a"],
        b"\xfe\xff\xd8": [],
    }.items():
        entry = f"/Annots[<</Subtype/Link/Dest<{name.hex()}>>>]"
        source = write_links(tmp_path / "in.pdf", entry, name=name)
        seen = run("rotate", PAGE_COMMANDS["rotate"], source)
        expected = [] if after == [name] else [line(source, "rotate", WORDS["LINKS"])]
        assert (seen.warnings, names_in(tmp_path / "out.pdf")) == (expected, after), name


def test_a_link_on_any_page_counts(run: Command, tmp_path: Path) -> None:
    source = write_links(tmp_path / "in.pdf", PLAIN["/A"], number=2, stores="older tree")
    for pages, wanted in (("1-3", True), ("2", True), ("1", False)):
        expected = [line(source, "extract", WORDS["LINKS"])] if wanted else []
        assert run("extract", f"{{s}} --pages {pages}", source).warnings == expected, pages


# --------------------------------------------------------------------------- #
# `merge`
# --------------------------------------------------------------------------- #

MIXED_UP: Final[str] = "link names (links that use them can lead to a page of another input)"
UTF_16: Final[bytes] = b"\xfe\xff\x00a"
#: Files with a link on page 1 to a name for page 2.
INPUTS: Final[dict[str, dict[str, Any]]] = {
    "A": {"entry": PLAIN["/Dest"]},
    "B": {"entry": PLAIN["/A"]},
    "other name": {"entry": "/Annots[<</Subtype/Link/Dest(b)>>]", "name": b"b"},
    "dead": {"entry": "/Annots[<</Subtype/Link/Dest(b)>>]", "name": b"z"},
    "both stores": {"entry": PLAIN["/Dest"], "stores": "tree older"},
    "button": {"entry": NOT_PLAIN["form button"]},
    "name object": {"entry": "/Annots[<</Subtype/Link/Dest/a>>]", "stores": "older"},
    "UTF-16": {"entry": f"/Annots[<</Subtype/Link/Dest<{UTF_16.hex()}>>>]", "name": UTF_16},
}


@pytest.mark.parametrize(
    ("inputs", "named"),
    [
        ("A,B", {"B": MIXED_UP}),
        ("A:1,B", {"A:1": MIXED_UP, "B": MIXED_UP}),  # without the target, B keeps the name
        ("A,B:1", {"B:1": MIXED_UP}),
        ("dead,other name", {"other name": MIXED_UP}),
        ("A,both stores", {"both stores": MIXED_UP}),
        ("both stores,A", {"both stores": MIXED_UP}),
        ("A,button", {"button": MIXED_UP}),
        ("A,name object", {"name object": WORDS["LINKS"]}),
        ("A,A", {}),
        ("A:1,A:2-3", {}),
        ("A:1,A:2-3,B", {"A:1": MIXED_UP, "B": MIXED_UP}),  # B keeps the name
        ("A:1,B,A", {"A:1": MIXED_UP, "B": MIXED_UP}),
        ("A,other name", {}),
        ("A,B:2-3", {}),  # the link of B is on page 1
        ("A:2-3,B", {}),
        ("A,B,button", {"B": MIXED_UP, "button": MIXED_UP}),
        ("button,B,other name,A", {"button": MIXED_UP, "A": MIXED_UP}),
        ("button,both stores", {"button": WORDS["LINKS"], "both stores": WORDS["LINKS"]}),
        ("UTF-16,A", {"UTF-16": WORDS["LINKS"], "A": MIXED_UP}),
    ],
)
def test_merge_names_an_input_whose_links_can_lead_to_another_one(
    inputs: str, named: dict[str, str], run: Command, tmp_path: Path
) -> None:
    given = inputs.split(",")
    for name in {name.partition(":")[0] for name in given}:
        write_links(tmp_path / name.replace(" ", "-"), **INPUTS[name])
    paths = {name: f"{tmp_path / name.replace(' ', '-')}" for name in given}
    expected = [line(paths[name], "merge", named[name]) for name in given if name in named]
    for more in (("--dry-run",), ()):
        seen = run("merge", " ".join(paths[name] for name in given), tmp_path, *more)
        assert (seen.code, seen.warnings) == (0, expected), more


def test_the_facts_have_no_link_name(tmp_path: Path) -> None:
    entry = f"/Annots[<</Subtype/Link/Dest({OWN})>>]"
    facts = facts_of(write_links(tmp_path / "in.pdf", entry, name=OWN.encode()).read_bytes())
    assert facts.page_count == 3 and len(facts.link_names) == 1
    assert OWN not in repr(facts)


@pytest.mark.parametrize(
    ("mode", "template", "lost"),
    [
        ("per-file", "{s}", "bookmarks"),
        ("none", "{s}", "bookmarks"),
        ("preserve", "{s}", "1 other bookmark"),
        ("preserve", "{s}:1", "2 other bookmarks"),
        ("preserve", "{s}:3", "bookmarks"),
        ("preserve", "{s}:2 {s}:1", "1 other bookmark"),
    ],
)
def test_merge_names_only_the_bookmarks_it_loses(
    mode: str, template: str, lost: str, run: Command, tmp_path: Path
) -> None:
    source = write_pdf(tmp_path / "in.pdf", ["BOOKMARKS"])
    label = template.split()[0].format(s=source)
    for more in ((), ("--dry-run",)):
        seen = run("merge", template, source, "--bookmarks", mode, *more)
        assert (seen.code, seen.warnings) == (0, [line(label, "merge", lost)]), more


def test_merge_with_preserve_says_nothing_if_all_bookmarks_are_kept(
    run: Command, tmp_path: Path
) -> None:
    source = write_pdf(tmp_path / "in.pdf", ["BOOKMARKS"])
    with pikepdf.open(source, allow_overwriting_input=True) as pdf:
        two = pdf.Root.Outlines.Last
        del two.First, two.Last, two.Count
        pdf.save()
    assert run("merge", "{s}", source, "--bookmarks", "preserve").warnings == []


def test_merge_names_each_input_once_the_first_one_too(run: Command, files: Files) -> None:
    same = f"{files.everything} {{p}} {files.everything}"
    seen = run("merge", same, files.nothing)
    assert seen.warnings == [line(files.everything, "merge", listed(WORDS))]


# --------------------------------------------------------------------------- #
# An input that needs a password, `stamp --from`, a batch, `--in-place`
# --------------------------------------------------------------------------- #

NOT_CHECKED: Final[str] = (
    "{}: {} does not carry an input's {} and other document-level content to its output; "
    "this input {}, so whether it has any was not checked"
)
LOCKED: Final[str] = "needs a password to read"
NOT_FULLY: Final[str] = "could not be read fully"
FOUR: Final[str] = "attached files, bookmarks, form, tags"
MERGE_FOUR: Final[str] = "attached files, form, tags, document language"


@pytest.mark.parametrize("name", PAGE_COMMANDS)
def test_an_input_that_needs_a_password_is_not_checked(
    name: str, run: Command, files: Files
) -> None:
    label = str(files.locked)
    four = "attached files, form, tags, document language" if name == "merge" else FOUR
    more = ("--allow-decrypted-output", "--password-file", str(files.password))
    for dry in ((), ("--dry-run",)):
        seen = run(name, PAGE_COMMANDS[name], files.locked, *more, *dry)
        assert seen.code == 0
        assert seen.warnings == [
            f"{label}: input is encrypted; {name} writes its output unencrypted",
            NOT_CHECKED.format(label, name, four, LOCKED),
        ]


def test_a_later_input_of_merge_that_needs_a_password_gets_one_line(
    run: Command, files: Files
) -> None:
    more = ("--allow-decrypted-output", "--password-file", str(files.password))
    seen = run("merge", "{p} {s}", files.locked, *more)
    what = "document /Info, XMP metadata packet, attached files, form, tags, document language"
    assert seen.warnings[1:] == [NOT_CHECKED.format(files.locked, "merge", what, LOCKED)]


def test_an_input_that_only_the_command_can_read_is_not_checked(
    run: Command, tmp_path: Path
) -> None:
    source = tmp_path / "damaged.pdf"
    source.write_bytes(raw_pdf("/Names <</"))
    with pytest.raises(pikepdf.PdfError):
        pikepdf.open(source)
    for more in ((), ("--dry-run",)):
        seen = run("rotate", PAGE_COMMANDS["rotate"], source, *more)
        assert seen.code == 0
        why = "could not be read fully"
        assert seen.warnings == [NOT_CHECKED.format(source, "rotate", FOUR, why)]
        # `merge` publishes the operand as it is typed, which is not how it is recorded.
        typed = f"{tmp_path}{os.sep}.{os.sep}damaged.pdf"
        seen = run("merge", f"{typed} {{p}}", source, *more)
        four = "attached files, form, tags, document language"
        assert seen.warnings == [NOT_CHECKED.format(typed, "merge", four, why)]
    seen = run("stamp", f"{{p}} --from {source}", source)
    folder = f"{tmp_path}{os.sep}"
    (warning,) = seen.warnings
    assert warning.removeprefix(folder) == (
        "damaged.pdf: stamp does not carry an input's layer settings to its output; "
        f"this input {why}, so whether it has any was not checked"
    )


def about(source: Path, seen: Run) -> list[str]:
    """The warnings for one input."""
    return [warning for warning in seen.warnings if warning.startswith(f"{source}:")]


@pytest.fixture(params=[RuntimeError, MemoryError])
def parts_fail(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Reading the parts fails at its first step. The file can be opened all the same."""

    def fails() -> None:
        raise request.param

    monkeypatch.setattr(pikepdf, "explicit_conversion", fails)


@pytest.mark.usefixtures("parts_fail")
@pytest.mark.parametrize(
    ("command", "lost"),
    [
        (f"rotate {PAGE_COMMANDS['rotate']}", f"{FOUR} and other document-level content"),
        ("compress {s}", None),
        ("merge {p} {s}", f"{MERGE_FOUR} and other document-level content"),
        ("stamp {p} --from {s}", "layer settings"),
    ],
)
def test_if_the_parts_cannot_be_read_an_encrypted_input_is_refused_all_the_same(
    command: str, lost: str | None, run: Command, files: Files, tmp_path: Path
) -> None:
    source = tmp_path / "owner.pdf"
    with pikepdf.open(files.everything) as pdf:
        pdf.save(source, encryption=pikepdf.Encryption(user="", owner="secret"))
    name, _, words = command.partition(" ")
    for dry in ((), ("--dry-run",)):
        assert run(name, words, source, *dry).code == 5
        assert not (tmp_path / "out.pdf").exists()
    expected = [f"{source}: input is encrypted; {name} writes its output unencrypted"]
    if lost is not None:
        expected.append(
            f"{source}: {name} does not carry an input's {lost} to its output; "
            f"this input {NOT_FULLY}, so whether it has any was not checked"
        )
    for dry in ((), ("--dry-run",)):
        seen = run(name, words, source, "--allow-decrypted-output", *dry)
        assert (seen.code, about(source, seen)) == (0, expected)


@pytest.mark.usefixtures("parts_fail")
def test_if_the_parts_cannot_be_read_info_is_named_all_the_same(
    run: Command, tmp_path: Path
) -> None:
    source = write_pdf(tmp_path / "titled.pdf", (), own="Title")
    with pikepdf.open(source, allow_overwriting_input=True) as pdf:
        packet = b"<x:xmpmeta xmlns:x='adobe:ns:meta/'/>"
        pdf.Root.Metadata = pdf.make_stream(packet, Type=Name.Metadata, Subtype=Name.XML)
        pdf.save()
    for dry in ((), ("--dry-run",)):
        seen = run("merge", "{p} {s}", source, *dry)
        assert about(source, seen) == [
            line(source, "merge", "document /Info and XMP metadata packet"),
            NOT_CHECKED.format(source, "merge", MERGE_FOUR, NOT_FULLY),
        ]


def test_of_the_stamp_file_only_layer_settings_are_named(
    run: Command, files: Files, tmp_path: Path
) -> None:
    others = write_pdf(tmp_path / "others.pdf", set(WORDS) - {"LAYERS"})
    for more in itertools.product(((), ("--allow-decrypted-output",)), ((), ("--dry-run",))):
        flags = [flag for flags in more for flag in flags]
        for stamp, wanted in (
            (files.everything, [line(files.everything, "stamp", WORDS["LAYERS"])]),
            (others, []),
        ):
            seen = run("stamp", f"{{s}} --from {stamp}", files.nothing, *flags)
            assert (seen.code, seen.warnings) == (0, wanted), (stamp, flags)
    # The input comes first, and a file that is both is named once.
    seen = run("stamp", f"{{s}} --from {files.everything}", others)
    named = [Path(warning.partition(":")[0]).name for warning in seen.warnings]
    assert named == ["others.pdf", "everything.pdf"]
    seen = run("stamp", "{s} --from {s}", files.everything)
    assert seen.warnings == [line(files.everything, "stamp", listed(WORDS))]


def test_a_stamp_file_that_needs_a_password_is_not_checked(run: Command, files: Files) -> None:
    more = ("--allow-decrypted-output", "--password-file", str(files.password))
    for dry in ((), ("--dry-run",)):
        seen = run("stamp", "{s} --from {locked}", files.nothing, *more, *dry)
        assert seen.code == 0
        folder = f"{files.locked.parent}{os.sep}"
        assert [warning.removeprefix(folder) for warning in seen.warnings] == [
            "locked.pdf: input is encrypted; stamp writes its output unencrypted",
            "locked.pdf: stamp does not carry an input's layer settings to its output; "
            f"this input {LOCKED}, so whether it has any was not checked",
        ]


def test_a_batch_names_each_input_that_is_written(
    run: Command, files: Files, tmp_path: Path
) -> None:
    garbage = tmp_path / "garbage.pdf"
    garbage.write_text("no PDF")
    for more in (("--dry-run",), ()):
        first = write_pdf(tmp_path / "first.pdf", ["LANGUAGE"])
        other = write_pdf(tmp_path / "other.pdf", ["TAGS"])
        command = f"{{s}} {garbage} {other} --pages 1 --angle 90"
        seen = run("rotate", command, first, "--in-place", *more)
        assert seen.code == 1
        assert seen.warnings == [
            line(first, "rotate", "document language"),
            line(other, "rotate", "tags"),
        ]


#: Runs that write nothing, and their exit codes.
WRITES_NOTHING: Final[dict[str, dict[str, int]]] = {
    "rotate": {"{s} --pages 1 --angle 90": 5},  # the output is there already
    "merge": {"{s} {p}": 5},
    "extract": {"{s} --pages 9": 2},
    "split": {"{s} --ranges 9": 2},
    "stamp": {"{s} --from {p} --from-page 9": 2},
    "delete": {"{s} --pages all": 5},
    "reorder": {"{s} --pages all,!all": 4},
    # Not without --allow-decrypted-output; and a page without words needs the engine.
    "ocr": {"{locked} --skip-text-pages": 5, "{scan}": 3},
    "watermark": {"{locked} --text X --allow-decrypted-output": 6},
}


@pytest.mark.parametrize("name", PAGE_COMMANDS)
def test_an_input_that_is_not_written_is_not_named(
    name: str, run: Command, files: Files, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", "")  # hides an engine that is there
    if name in ("rotate", "merge"):
        write_pdf(tmp_path / "out.pdf", ())
    for template, code in WRITES_NOTHING[name].items():
        for more in ((), ("--dry-run",)):
            seen = run(name, template, files.everything, *more, force=False)
            assert (seen.code, seen.warnings, seen.stderr) == (code, [], []), (template, more)


# --------------------------------------------------------------------------- #
# Damaged and hostile files
# --------------------------------------------------------------------------- #

OWN: Final[str] = "HOSTILE"


def test_no_text_of_the_file_is_in_a_warning(run: Command, tmp_path: Path) -> None:
    source = write_pdf(tmp_path / "in.pdf", WORDS, own=OWN)
    with pikepdf.open(source) as pdf:
        assert titles(pdf) == {OWN + "One", OWN + "Two", OWN + "Below"}
    for name, template in PAGE_COMMANDS.items():
        seen = run(name, template, source)
        assert seen.warnings == [line(source, name, listed(WORDS))]
        assert OWN not in seen.all_output


VALUES: Final[tuple[str, ...]] = (
    "7",
    "1.5",
    "true",
    "null",
    "/HOSTILE",
    "(HOSTILE)",
    "[1 (HOSTILE) /HOSTILE null]",
    "<</HOSTILE(HOSTILE)>>",
    "<</#ff#fe(x)>>",
    "99 0 R",
    "1 0 R",
    "3 0 R",
    "4 0 R",
)


def test_a_wrong_type_never_raises_and_never_puts_text_into_the_line() -> None:
    entries = sorted(pikepdf_structure._KNOWN_ENTRIES - {"/Type", "/Pages"})
    inner = ("/EmbeddedFiles", "/JavaScript", "/First", "/Fields", "/K", "/Nums", "/OCGs", "/D")
    for value in VALUES:
        catalogs = [f"{entry} {value}" for entry in entries]
        catalogs += [f"{entry}<<{key} {value}>>" for entry in entries for key in inner]
        catalogs += [f"/Names<</EmbeddedFiles<<{key} {value}>>>>" for key in ("/Names", "/Kids")]
        for catalog in catalogs:
            facts = facts_of(raw_pdf(catalog, "4 0 R"))
            for text in carriage.carriage_warnings("rotate", "x.pdf", facts):
                assert OWN not in text, catalog
        for note in (value, f"[{value}]", f"[<</Dest {value}>>]", f"[<</A<</D {value}>>>>]"):
            facts_of(raw_pdf("/Dests<</a 1>>", "4 0 R", annots=note))


@pytest.fixture
def ten_seconds() -> Iterator[None]:
    """Ends a test that does not end, and not as an ``Exception``, which the reader catches."""

    def late(*_: object) -> None:
        pytest.fail("no end after 10 seconds")

    before = signal.signal(signal.SIGALRM, late)
    signal.alarm(10)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, before)


@pytest.mark.usefixtures("ten_seconds")
def test_a_loop_ends_and_gives_no_number(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pikepdf_structure, "_PARTS_LIMIT", 100)
    for catalog, content in (
        ("/Names<</EmbeddedFiles 4 0 R>>", "<</Names[(a) 3 0 R]/Kids[4 0 R 4 0 R]>>"),
        ("/Outlines<</First 4 0 R>>", "<</Title(a)/Next 4 0 R/First 4 0 R>>"),
        ("/Names<</EmbeddedFiles 4 0 R>>", "<</Names[" + "(a)<</A 1>>" * 101 + "]>>"),
        ("/AF 4 0 R", "[" + "<</A 1>>" * 101 + "]"),
    ):
        facts = facts_of(raw_pdf(catalog, content))
        assert facts.parts is not None and len(facts.parts) == 1, catalog
        assert (facts.file_count, facts.bookmark_count) in ((None, 0), (0, None)), catalog
        (text,) = carriage.carriage_warnings("rotate", "x.pdf", facts)
        assert not re.search(r"\d", text), text
    notes = "[" + "<<>>" * 101 + "]"
    facts = facts_of(raw_pdf("/Dests<</a 1>>", annots=notes))
    assert facts.parts == frozenset({structure.DocumentPart.LINKS}) and facts.link_pages is None


def test_the_limit_counts_for_all_trees_of_a_part_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pikepdf_structure, "_PARTS_LIMIT", 100)
    empty = "<</Names[" + "(a)null" * 9 + "]>>"  # ten with the tree itself, and no value
    for trees, parts in ((10, set()), (11, {structure.DocumentPart.OTHER})):
        names = "".join(f"/K{number} 4 0 R" for number in range(trees))
        assert parts_in(raw_pdf(f"/Names<<{names}>>", empty)) == parts, trees
    for listed_files, wanted in ((50, 2), (51, None)):
        both = "/AF[" + "4 0 R " * listed_files + "]/Names<</EmbeddedFiles 5 0 R>>"
        tree = "<</Names[" + "(a)<<>>" + "(a)null" * 48 + "]>>"
        assert facts_of(raw_pdf(both, "<<>>", tree)).file_count == wanted, listed_files


def test_too_many_keys_are_not_looked_at(monkeypatch: pytest.MonkeyPatch) -> None:
    class Keys(dict[str, Any]):
        def keys(self) -> Any:
            raise AssertionError

    monkeypatch.setattr(pikepdf_structure, "_PARTS_LIMIT", 100)
    for template, part in {
        "{}": structure.DocumentPart.OTHER,
        "/ViewerPreferences<<{}>>": structure.DocumentPart.VIEW,
    }.items():
        for number, parts in ((90, set()), (101, {part})):
            keys = "".join(f"/K{key} false" for key in range(number))
            assert parts_in(raw_pdf(template.format(keys))) == parts, (template, number)
    assert pikepdf_structure._other({}, Keys.fromkeys(map(str, range(101))))


def test_if_not_all_links_are_read_the_line_says_that(
    run: Command, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pikepdf_structure, "_PARTS_LIMIT", 100)
    plain = "<</Subtype/Link/Dest(a)>>"
    chain = "<</Subtype/Link/A" + "<</S/URI/Next" * 101 + "<<>>" + ">>" * 102
    for entry, pages, read in (
        (f"/Annots[{plain * 97}]", 3, True),  # and one for each page
        (f"/Annots[{plain * 98}]", 3, False),
        ("", 100, True),
        ("", 101, False),
        (f"/Annots[{chain}]", 3, False),
        ("/AA<<" + "".join(f"/K{key}<<>>" for key in range(98)) + ">>", 3, False),
    ):
        source = write_links(tmp_path / "in.pdf", entry, pages=pages)
        words = "link names (not all links could be checked)"
        expected = [] if read else [line(source, "rotate", words)]
        assert run("rotate", PAGE_COMMANDS["rotate"], source).warnings == expected, entry[:60]


@pytest.mark.usefixtures("ten_seconds")
def test_one_long_value_that_is_named_often_is_not_read_often() -> None:
    number, often = f"0.{'0' * 900_000}1", 19_000
    for catalog in (
        "/AF[" + "4 0 R " * often + "]",
        "/Names<<" + "".join(f"/K{key} 4 0 R" for key in range(often)) + ">>",
    ):
        assert parts_in(raw_pdf(catalog, number)) == set()
    links = "[" + "<</Dest 4 0 R>>" * 30 + "]"
    facts = facts_of(raw_pdf("/Dests<</a 1>>", "/" + "n" * 900_000, annots=links))
    assert facts.link_pages is None  # 30 times 900 KB is over the limit


def test_a_part_that_cannot_be_read_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: Any) -> Any:
        raise RuntimeError

    monkeypatch.setattr(pikepdf_structure, "_dictionary", lambda value: value)
    monkeypatch.setattr(pikepdf_structure, "_array", broken)
    parts = parts_in(raw_pdf("/Outlines 7"))
    assert {structure.DocumentPart.FILES, structure.DocumentPart.INTENTS} <= parts


def test_an_opening_action_that_cannot_be_read_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: Any) -> Any:
        raise RuntimeError

    monkeypatch.setattr(pikepdf_structure, "_opening", broken)
    parts = parts_in(raw_pdf("/OpenAction<</S/JavaScript/JS(a)>>"))
    assert parts == {structure.DocumentPart.OTHER}


# --------------------------------------------------------------------------- #
# README
# --------------------------------------------------------------------------- #


def test_the_readme_names_the_page_commands() -> None:
    text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    section = text.partition("### What a write does not carry")[2].partition("\n## ")[0]
    (named,) = re.findall(r"^\*\*Dropped with a warning\.\*\* (.*?) drop files", section, re.M)
    droppers = {name for name, row in CARRIAGE.items() if Drop.DROPS in row.parts.values()}
    assert set(re.findall(r"`([^`]+)`", named)) == droppers == set(PAGE_COMMANDS)
    (example,) = re.findall(r"`report\.pdf: (.*?)`", section)
    parts = frozenset(
        {
            structure.DocumentPart.FILES,
            structure.DocumentPart.BOOKMARKS,
            structure.DocumentPart.TAGS,
        }
    )
    facts = CarriageFacts(False, True, frozenset(), None, False, parts, file_count=2)
    (wanted,) = carriage.carriage_warnings("rotate", "report.pdf", facts)
    assert f"report.pdf: {example}" == wanted
