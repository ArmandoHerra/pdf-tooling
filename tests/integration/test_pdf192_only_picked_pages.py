"""PDF-192 -- `extract`, `delete`, `split`, `merge` with picked pages, and `stamp --from`
write the picked pages, with what these have.

A page can refer to any object of its document. One file refers to other pages in many ways,
and each way has its own words, so a failure names the way. The words are looked for by
`tests/remanence.py`, which reads each object and stream of an output. The other tests compare
what the picked pages hold with the source, object by object.
"""

from __future__ import annotations

import io
import sys
import warnings
import zlib
from pathlib import Path
from typing import Any, Final

import pikepdf
import pypdf
import pypdfium2
import pytest

TESTS_DIR = Path(__file__).resolve().parents[1]
if str(TESTS_DIR) not in sys.path:  # pragma: no cover - import plumbing
    sys.path.insert(0, str(TESTS_DIR))

import remanence  # noqa: E402
from pdf_tooling.adapters import pypdf_structure  # noqa: E402
from registry import run_cli  # noqa: E402

pytestmark = pytest.mark.e2e

FONT: Final = b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"
Objects = dict[int, bytes]


def stream(data: bytes, entries: bytes = b"") -> bytes:
    data = zlib.compress(data)
    return b"<<%s/Filter/FlateDecode/Length %d>>stream\n%s\nendstream" % (entries, len(data), data)


def words(text: str) -> bytes:
    return stream(b"BT /F1 18 Tf 72 700 Td (%s) Tj ET" % text.encode())


def drawing(text: str) -> bytes:
    form = b"/Type/XObject/Subtype/Form/BBox[0 0 200 30]/Resources<</Font<</F1 9 0 R>>>>"
    return stream(b"0.8 g 0 0 200 30 re f 0 g BT /F1 9 Tf 5 8 Td (%s) Tj ET" % text.encode(), form)


def page(contents: int, more: bytes = b"") -> bytes:
    return (
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents %d 0 R"
        b"/Resources<</Font<</F1 9 0 R>>>>%s>>" % (contents, more)
    )


def note(kind: bytes, more: bytes = b"") -> bytes:
    return b"<</Type/Annot/Subtype/%s/F 4/Rect[72 300 272 330]%s>>" % (kind, more)


def build(objects: Objects, info: int = 0) -> bytes:
    out, offsets = b"%PDF-1.7\n", {}
    for number, body in sorted(objects.items()):
        offsets[number] = len(out)
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    start, size = len(out), max(objects) + 1
    out += b"xref\n0 %d\n0000000000 65535 f \n" % size
    for number in range(1, size):
        used = number in offsets
        out += b"%010d %05d %c \n" % (offsets.get(number, 0), 0 if used else 65535, b"fn"[used])
    more = b"/Info %d 0 R" % info if info else b""
    return out + b"trailer\n<</Size %d/Root 1 0 R%s>>\nstartxref\n%d\n%%%%EOF\n" % (
        size,
        more,
        start,
    )


# --------------------------------------------------------------------------- #
# Ways to refer to another page. `@p` is that page, `@a` to `@d` are objects that belong
# to it, and `@w` is the way's own word. What starts with "stream" is the content of one.
# --------------------------------------------------------------------------- #

GO: Final = b"<</S/GoTo/D[@p 0 R/Fit]>>"
NOTE: Final = b"<</Type/Annot/Subtype/Text/Rect[0 0 9 9]/P @p 0 R/Contents(@w)%s>>"
FIELD: Final = b"<</FT/Tx/T(f)/V(@w)%s>>"
#: way -> (what page 1 has in /Annots, what page 1 has beside it, the other page's objects)
WAYS: Final[dict[str, tuple[bytes, bytes, dict[bytes, bytes]]]] = {
    "dest": (note(b"Link", b"/Dest[@p 0 R/Fit]"), b"", {}),
    "dest-list": (note(b"Link", b"/Dest @a 0 R"), b"", {b"@a": b"[@p 0 R/Fit]"}),
    "goto": (note(b"Link", b"/A" + GO), b"", {}),
    "goto-object": (note(b"Link", b"/A @a 0 R"), b"", {b"@a": GO}),
    "next": (note(b"Link", b"/A<</S/URI/URI(u:)/Next[%s]>>" % GO), b"", {}),
    "button": (note(b"Widget", b"/FT/Btn/T(x)/AA<</E%s>>" % GO), b"", {}),
    "opened": (b"", b"/AA<</O%s>>" % GO, {}),
    "steps": (b"", b"/PresSteps<</Type/NavNode/NA%s>>" % GO, {}),
    "separation": (b"", b"/SeparationInfo<</Pages[3 0 R @p 0 R]/DeviceColorant/Black>>", {}),
    "private": (b"", b"/PieceInfo<</App<</Private<</Next @p 0 R>>>>>>", {}),
    "on-page": (note(b"Text", b"/P @p 0 R"), b"", {}),
    "reply": (note(b"Text", b"/IRT @a 0 R"), b"", {b"@a": NOTE % b""}),
    "reply-bare": (
        note(b"Text", b"/IRT @a 0 R"),
        b"",
        {b"@a": b"<</Subtype/Text/Rect[0 0 9 9]/Contents(@w)>>"},
    ),
    "popup": (
        note(b"Text", b"/Popup @a 0 R"),
        b"",
        {
            b"@a": NOTE.replace(b"Text", b"Popup") % b"/Parent @b 0 R",
            b"@b": NOTE % b"/Popup @a 0 R",
        },
    ),
    "hide": (note(b"Link", b"/A<</S/Hide/T[@a 0 R]>>"), b"", {b"@a": NOTE % b"/FT/Tx/T(f)"}),
    "screen": (note(b"Link", b"/A<</S/Rendition/OP 0/AN @a 0 R>>"), b"", {b"@a": NOTE % b""}),
    "field": (
        note(b"Widget", b"/FT/Btn/T(x)/A<</S/ResetForm/Fields[@b 0 R]>>"),
        b"",
        {b"@a": NOTE % b"/Parent @b 0 R", b"@b": FIELD % b"/Kids[@a 0 R]"},
    ),
    "field-tree": (
        note(b"Widget", b"/FT/Btn/T(x)/A<</S/SubmitForm/F(u:)/Fields[@c 0 R]>>"),
        b"",
        {
            b"@a": NOTE % b"/Parent @b 0 R",
            b"@b": FIELD % b"/Parent @c 0 R/Kids[@a 0 R]",
            b"@c": b"<</T(@w)/Kids[@b 0 R @c 0 R]>>",
        },
    ),
    "field-inherits": (
        note(b"Widget", b"/FT/Btn/T(x)/A<</S/ResetForm/Fields[@b 0 R @d 0 R]>>"),
        b"",
        {
            b"@a": NOTE % b"/Parent @b 0 R",
            b"@b": b"<</T(f)/TU(@w)/Parent @c 0 R/Kids[@a 0 R]>>",
            b"@c": FIELD % b"/Kids[@b 0 R @d 0 R]",
            b"@d": b"<</TU(@w)/Parent @c 0 R/Kids[@a 0 R]>>",
        },
    ),
    "popup-alone": (
        note(b"Link", b"/A<</S/Hide/T @a 0 R>>"),
        b"",
        {b"@a": note(b"Popup", b"/Contents(@w)")},
    ),
    "part": (
        note(b"Link", b"/A<</S/GoToDp/Dp @a 0 R>>/PA<</S/GoToDp/Dp @b 0 R/Next @d 0 R>>"),
        b"",
        {
            b"@a": b"<</Start @p 0 R/DPM<</Own(@w)>>>>",
            b"@b": b"<</DParts[[@a 0 R]]/DPM<</Own(@w)>>>>",
            b"@c": b"<</Type/DPart/Parent @b 0 R/DPM<</Own(@w)>>>>",
            b"@d": b"<</S/GoToDp/Dp @c 0 R>>",
        },
    ),
    "field-alone": (
        note(b"Widget", b"/FT/Btn/T(x)/A<</S/ResetForm/Fields[@a 0 R]>>"),
        b"",
        {b"@a": FIELD % b""},
    ),
    "thread": (
        note(b"Link", b"/A<</S/Thread/D @a 0 R/B @b 0 R>>"),
        b"",
        {
            b"@a": b"<</F @b 0 R/I<</Title(@w)>>>>",
            b"@b": b"<</T @a 0 R/N @b 0 R/V @b 0 R/P @p 0 R/R[0 0 9 9]/X(@w)>>",
        },
    ),
    "structure": (
        note(b"Link", b"/A<</S/GoTo/D[@p 0 R/Fit]/SD[@a 0 R/Fit]>>"),
        b"",
        {
            b"@a": b"<</S/P/P @b 0 R/Alt(@w)>>",
            b"@b": b"<</S/Sect/P @c 0 R/K[@a 0 R]/ActualText(@w)>>",
            b"@c": b"<</Type/StructTreeRoot/K @b 0 R>>",
        },
    ),
    "structure-page": (
        note(b"Link", b"/A<</S/GoTo/D[@p 0 R/Fit]/SD[@a 0 R/Fit]>>"),
        b"",
        {b"@a": b"<</S/P/Pg @p 0 R/ActualText(@w)>>"},
    ),
    "no-tree": (
        note(b"Link", b"/Dest[@a 0 R/Fit]"),
        b"",
        {b"@a": b"<</MediaBox[0 0 9 9]/Contents @b 0 R>>", b"@b": b"stream (@w)"},
    ),
    "page-tree": (note(b"Link", b"/Dest[2 0 R/Fit]"), b"", {}),
    "document": (b"", b"/PieceInfo<</App<</Private 1 0 R>>>>", {}),
    "info": (b"", b"", {b"@a": b"<</Own @p 0 R/More @b 0 R>>", b"@b": NOTE % b""}),
    "typed": (
        b"",
        b"/PieceInfo<</App<</Private[@a 0 R]>>>>",
        {b"@a": b"<</Type/Page/Contents @b 0 R>>", b"@b": b"stream (@w)"},
    ),
}
#: The article that page 1 and the last page share. Page 1 keeps its own part of it.
BEAD: Final = b"<</T 30 0 R/N %d 0 R/V %d 0 R/P %d 0 R/R[0 0 9 9]/X(%s)>>"
WORD: Final = {
    way: f"WAY{index:02}Q{way.replace('-', '').upper()}" for index, way in enumerate(WAYS)
}
OWN_WORDS: Final = ("PICKEDFIRST", "PICKEDLAST", "PICKEDBEAD")
OTHERS: Final = {"OTHERBEAD", "OTHERTITLE"} | {
    kind + WORD[way]
    for way, (_, _, things) in WAYS.items()
    for kind in ("TEXT", "THING")
    if kind == "TEXT" or any(b"@w" in body for body in things.values())
}


def one_file_with_every_way() -> bytes:
    """Page 1 refers to page 2 in the first way, to page 3 in the second, and so on."""
    count = len(WAYS)
    kids, first, notes, beside = [3], 100, b"", {b"/B": b"[31 0 R]"}
    objects: Objects = {9: FONT}
    private = b""
    for index, (way, (listed, entries, things)) in enumerate(WAYS.items()):
        base = first + 10 * index
        names = {b"@p": base, b"@a": base + 2, b"@b": base + 3, b"@c": base + 4, b"@d": base + 5}

        def fill(text: bytes, names: dict[bytes, int] = names, way: str = way) -> bytes:
            for name, number in names.items():
                text = text.replace(name, b"%d" % number)
            text = text.replace(b"@w", b"THING" + WORD[way].encode())
            return (
                stream(text.removeprefix(b"stream") + b" pop")
                if text.startswith(b"stream")
                else text
            )

        kids.append(base)
        its_notes = b" ".join(b"%d 0 R" % names[n] for n in things if b"/Rect" in things[n])
        objects[base] = page(base + 1, b"/Annots[%s]" % its_notes)
        objects[base + 1] = words("TEXT" + WORD[way])
        objects |= {names[name]: fill(body) for name, body in things.items()}
        if listed:
            objects[base + 9] = fill(listed)
            notes += b"%d 0 R " % (base + 9)
        if entries.startswith(b"/PieceInfo"):
            private += b"/%s%s" % (
                way.encode(),
                fill(entries.removeprefix(b"/PieceInfo<</App")[:-2]),
            )
        elif entries:
            key = entries[: entries.index(b"<")]
            beside[key] = fill(entries[len(key) :])
    beside[b"/PieceInfo"] = b"<<%s>>" % private
    kids.append(5)
    objects[1] = b"<</Type/Catalog/Pages 2 0 R/Threads[30 0 R]>>"
    objects[2] = b"<</Type/Pages/Count %d/Kids[%s]>>" % (
        count + 2,
        b" ".join(b"%d 0 R" % kid for kid in kids),
    )
    more = b"".join(key + value for key, value in beside.items())
    objects[3] = page(4, b"/Annots[%s]%s" % (notes, more))
    objects[4], objects[6] = words("PICKEDFIRST"), words("PICKEDLAST")
    objects[5] = page(6)
    objects[30] = b"<</Type/Thread/F 31 0 R/I<</Title(OTHERTITLE)>>>>"
    objects[31] = BEAD % (32, 32, 3, b"PICKEDBEAD")
    objects[32] = BEAD % (31, 31, first, b"OTHERBEAD")
    return build(objects, info=first + 10 * list(WAYS).index("info") + 2)


def every_word(source: Path, password: str = "") -> set[str]:
    return set(remanence.scan(source, [*OTHERS, *OWN_WORDS], password).decoded_hits)


def plain() -> bytes:
    catalog, pages = b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>"
    return build({1: catalog, 2: pages, 3: page(4), 4: words("PLAIN"), 9: FONT})


LAST: Final = len(WAYS) + 2
#: command -> its arguments and which of `OWN_WORDS` its output has
COMMANDS: Final[dict[str, tuple[str, set[str]]]] = {
    "extract": ("extract IN --pages 1 -O OUT", {"PICKEDFIRST", "PICKEDBEAD"}),
    "extract-back": (f"extract IN --pages {LAST},1 -O OUT", set(OWN_WORDS)),
    "extract-twice": ("extract IN --pages 1,1 -O OUT", {"PICKEDFIRST", "PICKEDBEAD"}),
    "delete": (f"delete IN --pages 2-{LAST - 1} -O OUT", set(OWN_WORDS)),
    "split": ("split IN --each-page --out-dir PARTS", {"PICKEDFIRST", "PICKEDBEAD"}),
    "merge": (f"merge IN:1 IN:{LAST} -O OUT", set(OWN_WORDS)),
    "stamp": ("stamp PLAIN --from IN -O OUT", {"PICKEDFIRST"}),
}


@pytest.mark.parametrize("locked", [False, True], ids=["open", "locked"])
@pytest.mark.parametrize("command", COMMANDS)
def test_an_output_has_only_the_picked_pages(command: str, locked: bool, tmp_path: Path) -> None:
    source, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    source.write_bytes(one_file_with_every_way())
    assert every_word(source) == OTHERS | set(OWN_WORDS)
    (tmp_path / "plain.pdf").write_bytes(plain())
    line, own = COMMANDS[command]
    names = {"IN": source, "OUT": out, "PLAIN": tmp_path / "plain.pdf", "PARTS": tmp_path / "parts"}
    arguments = line.split()
    for name, path in names.items():
        arguments = [a.replace(name, str(path), 1) if a.startswith(name) else a for a in arguments]
    if locked:
        with (
            warnings.catch_warnings(action="ignore"),  # this file's fields are in no /AcroForm
            pikepdf.open(source, allow_overwriting_input=True) as pdf,
        ):
            pdf.save(source, encryption=pikepdf.Encryption(user="u", owner="o"))
        (tmp_path / "pw").write_text("u")
        (tmp_path / "pw").chmod(0o600)
        arguments += ["--password-file", str(tmp_path / "pw"), "--allow-decrypted-output"]
    result = run_cli(*arguments)
    assert result.returncode == 0, result.stderr
    if command == "split":
        out = min((tmp_path / "parts").iterdir())
    assert every_word(out) == own
    with pikepdf.open(out) as pdf:
        pages = [o for o in pdf.objects if isinstance(o, pikepdf.Dictionary) and "/MediaBox" in o]
        assert len(pages) == len(pdf.pages)


# --------------------------------------------------------------------------- #
# What the picked pages hold
# --------------------------------------------------------------------------- #

#: Names that a page may give to a font or a drawing, though they mark other objects elsewhere.
NAMES: Final = b"MediaBox Rect Subtype FT T Kids Count N V R S P K Pg F I Type".split()


def named(first: int, step: int) -> bytes:
    return b"<<%s>>" % b"".join(b"/%s %d 0 R" % (n, first + step * i) for i, n in enumerate(NAMES))


def link(target: bytes) -> bytes:
    return note(b"Link", target)


#: Three pages, objects 3 to 5. Each case gives the entries of page 1 and more objects.
KEPT: Final[dict[str, tuple[bytes, Objects]]] = {
    "notes": (
        b"/Annots[20 0 R 21 0 R 22 0 R 24 0 R]",
        {
            20: note(b"Text", b"/P 3 0 R/Contents(note)/Popup 21 0 R"),
            21: note(b"Popup", b"/Parent 20 0 R/Open true"),
            22: note(b"Text", b"/P 3 0 R/Contents(reply)/IRT 20 0 R/Popup 23 0 R"),
            23: note(b"Popup", b"/Parent 22 0 R/P 3 0 R"),
            24: note(b"FreeText", b"/DA(/F1 9 Tf)/Contents(free)/AP<</N 25 0 R>>"),
            25: drawing("free"),
        },
    ),
    "note-list": (
        b"/Annots 26 0 R",
        {26: b"[20 0 R]", 20: note(b"Stamp", b"/AP<</N 25 0 R>>"), 25: drawing("own")},
    ),
    "look-with-a-rectangle": (
        b"/Annots[20 0 R]",
        {
            20: note(b"Stamp", b"/AP<</N 21 0 R>>"),
            21: stream(
                b"0.5 g 0 0 200 30 re f",
                b"/Type/XObject/Subtype/Form/BBox[0 0 200 30]/Rect[0 0 200 30]",
            ),
        },
    ),
    "one-note": (b"/Annots 20 0 R", {20: note(b"Text", b"/Contents(not in a list)")}),
    "form": (
        b"/Annots[20 0 R 21 0 R 24 0 R]",
        {
            20: note(b"Widget", b"/FT/Tx/T(a)/V(value)/DA(/F1 9 Tf)/AP<</N 25 0 R>>"),
            21: note(b"Widget", b"/AS/Yes/AP<</N 27 0 R>>"),
            22: b"<</FT/Btn/Ff 32768/T(r)/V/Yes/Kids[23 0 R]>>",
            23: b"<</Kids[21 0 R 22 0 R]/T(s)>>",
            24: note(b"Widget", b"/FT/Btn/T(b)/A<</S/ResetForm/Fields[20 0 R 22 0 R]>>"),
            25: drawing("value"),
            27: b"<</Yes 25 0 R/Off 28 0 R>>",
            28: drawing("off"),
        },
    ),
    "names": (
        b"/Annots[20 0 R]",
        {
            6: stream(
                b" ".join(
                    b"q 1 0 0 1 72 %d cm /%s Do Q" % (30 + 38 * i, n) for i, n in enumerate(NAMES)
                )
                + b" BT /N 20 Tf 72 740 Td (names) Tj ET"
            ),
            20: note(b"Stamp", b"/AS/N/AP<</N 32 0 R>>"),
            31: named(9, 0),
            32: named(40, 1),
            **{40 + i: drawing(n.decode()) for i, n in enumerate(NAMES)},
        },
    ),
    "beside": (
        b"/Thumb 20 0 R/Metadata 21 0 R/AF[22 0 R]/PieceInfo<</App<</Private 24 0 R>>>>/Tabs/S"
        b"/VP[<</Type/Viewport/BBox[0 0 9 9]/Measure 25 0 R>>]/AA<</O<</S/JavaScript/JS 23 0 R>>>>"
        b"/DPart 26 0 R/Annots[27 0 R 28 0 R 29 0 R]",
        {
            20: stream(
                b"Z" * 1200,
                b"/Subtype/Image/Width 20/Height 20/ColorSpace/DeviceRGB/BitsPerComponent 8",
            ),
            21: stream(b"<x/>", b"/Type/Metadata/Subtype/XML"),
            22: b"<</Type/Filespec/F(a)/EF<</F 23 0 R>>>>",
            23: stream(b"app.alert(1)"),
            24: b"<</Data[1 2 3]/Name(own)/FT(text)/Type(/Pages)/S(text)/P<</K[]>>/Own 37 0 R>>",
            25: b"<</Type/Measure/Subtype/RL/R(1)/X[]/D[]/A[]>>",
            26: b"<</Type/DPart/Start 3 0 R/DPM<</A(part)>>>>",
            27: note(b"FileAttachment", b"/FS 22 0 R"),
            28: link(b"/A<</S/Rendition/OP 0/AN 29 0 R/R 38 0 R>>"),
            38: b"<</S/MR/N(clip)/P 33 0 R/C 34 0 R>>",
            29: note(b"Screen", b"/P 3 0 R/T(s)/OC 35 0 R"),
            33: b"<</Type/MediaPlayParams/BE<</C true>>/K 1>>",
            34: b"<</S/MCD/CT(video/mp4)/D 22 0 R>>",
            35: b"<</Type/OCMD/OCGs[36 0 R]/P/AnyOn>>",
            36: b"<</Type/OCG/Name(layer)>>",
            37: b"<</FT/Own/Name(no field)/DParts[/Own 1]>>",
        },
    ),
}


def three_pages(entries: bytes, objects: Objects) -> bytes:
    pages: Objects = {
        1: b"<</Type/Catalog/Pages 2 0 R>>",
        2: b"<</Type/Pages/Kids[3 0 R 4 0 R 5 0 R]/Count 3>>",
        **{n: page(n + 3) for n in (4, 5)},
        **{n: words(f"Page {n - 5}") for n in (6, 7, 8)},
        9: FONT,
    }
    names = b"/Resources<</Font 31 0 R/XObject 32 0 R>>" if 31 in objects else b""
    pages[3] = page(6, entries)
    if names:
        pages[3] = pages[3].replace(b"/Resources<</Font<</F1 9 0 R>>>>", names)
    return build(pages | objects)


@pytest.mark.parametrize("key", [b"/A", b"/Popup", b"/Resources", b"/Font", b"inherited"])
def test_an_entry_that_has_to_be_a_dictionary_stays_one(key: bytes, tmp_path: Path) -> None:
    """Damaged: it names page 2, or the page tree. Neither command ends in an error."""
    path, out, other = tmp_path / "in.pdf", tmp_path / "out.pdf", tmp_path / "plain.pdf"
    if key == b"inherited":  # by page 1, from the page tree
        tree = b"<</Type/Pages/Kids[3 0 R 4 0 R 5 0 R]/Count 3/Resources 4 0 R>>"
        sheet_one = page(6).replace(b"/Resources<</Font<</F1 9 0 R>>>>", b"")
        source, key = three_pages(b"", {2: tree, 3: sheet_one}), b"/Resources"
    elif key in (b"/Resources", b"/Font"):
        old = b"/Resources<</Font<</F1 9 0 R>>>>"
        new = b"/Resources 2 0 R" if key == b"/Resources" else b"/Resources<</Font 4 0 R>>"
        source = three_pages(b"", {}).replace(old, new.ljust(len(old)), 1)
    else:
        source = three_pages(b"/Annots[20 0 R]", {20: note(b"Text", key + b" 4 0 R")})
    path.write_bytes(source)
    other.write_bytes(plain())
    for line in (
        ["extract", str(path), "--pages", "1", "-O", str(out)],
        ["stamp", str(other), "--from", str(path), "-O", str(out), "--force"],
    ):
        result = run_cli(*line)
        assert result.returncode == 0, result.stderr
        with pikepdf.open(out) as pdf:
            sheet = pdf.pages[0].obj
            holder = sheet if key == b"/Resources" else sheet.get("/Annots", [sheet.Resources])[0]
            value = holder.get(pikepdf.Name(key.decode()))
            assert isinstance(value, pikepdf.Dictionary)
            assert "/Kids" not in value
            assert "/MediaBox" not in value


def test_a_page_tree_that_names_something_else(tmp_path: Path) -> None:
    """Damaged: the tree lists the content, the resources or the font of page 1 as pages."""
    font_list = b"/Resources<</Font<</F1 9 0 R>>>>"
    source = three_pages(b"", {10: b"<</Font 11 0 R>>", 11: b"<</F1 9 0 R>>"})
    source = source.replace(font_list, b"/Resources 10 0 R".ljust(len(font_list)))
    for wrong in (b"6", b"9", b"10", b"11"):
        path = tmp_path / "in.pdf"
        tree = b"/Kids[3 0 R %s 0 R]/Count 2>>" % wrong
        path.write_bytes(source.replace(b"/Kids[3 0 R 4 0 R 5 0 R]/Count 3>>", tree.ljust(34)))
        assert look(picked(path, 1), 0) == look(source, 0)


# --------------------------------------------------------------------------- #
# What page 1 names and no page lists
# --------------------------------------------------------------------------- #

RENDITION: Final = b"/A<</S/Rendition/OP 0/AN @a 0 R>>"
HIDE: Final = b"/A<</S/Hide/T @a 0 R>>"
THREAD: Final = b"/A<</S/Thread/D @a 0 R/B @b 0 R>>"
TITLE: Final = b"<</Type/Thread/F @b 0 R/I<</Title(@w)>>>>"
PART: Final = b"<</Type/Bead/T @a 0 R/N %s 0 R/V %s 0 R/P %d 0 R/R[0 0 9 9]>>"
#: what it is -> (the entry of page 1's link, the objects, whether pages 1 and 3 have it alone).
#: `@a` to `@c` are the objects. Pages 1 to 3 are objects 3 to 5; page 2 lists `@l`.
ON_NO_PAGE: Final[dict[str, tuple[bytes, dict[bytes, bytes], bool]]] = {
    "note": (RENDITION, {b"@a": note(b"Screen", b"/T(@w)")}, True),
    "note-of-page-1": (RENDITION, {b"@a": note(b"Screen", b"/T(@w)/P 3 0 R")}, True),
    "note-of-page-2": (RENDITION, {b"@a": note(b"Screen", b"/T(@w)/P 4 0 R")}, False),
    "note-of-no-object": (RENDITION, {b"@a": note(b"Screen", b"/T(@w)/P 99 0 R")}, True),
    "note-in-list-2": (RENDITION, {b"@l": note(b"Screen", b"/T(@w)")}, False),
    "popup": (
        RENDITION,
        {
            b"@a": note(b"Screen", b"/Popup @b 0 R"),
            b"@b": note(b"Popup", b"/Parent @a 0 R/Contents(@w)"),
        },
        True,
    ),
    "reply": (
        HIDE,
        {b"@a": note(b"Text", b"/Contents(@w)/IRT @b 0 R"), b"@b": note(b"Text", b"/IRT @a 0 R")},
        False,
    ),
    "reply-to-2": (
        HIDE,
        {b"@a": note(b"Text", b"/Contents(@w)/IRT @l 0 R"), b"@l": note(b"Text")},
        False,
    ),
    "text": (HIDE, {b"@a": note(b"Text", b"/Contents(@w)")}, False),
    "text-of-page-1": (HIDE, {b"@a": note(b"Text", b"/Contents(@w)/P 3 0 R")}, True),
    "text-of-no-page": (
        HIDE,
        {b"@a": note(b"Text", b"/Contents(@w)/P @b 0 R"), b"@b": b"<</Type/Page/Parent 2 0 R>>"},
        False,
    ),
    "popup-alone": (HIDE, {b"@a": note(b"Popup", b"/Contents(@w)")}, True),
    "popup-of-no-object": (HIDE, {b"@a": note(b"Popup", b"/Contents(@w)/Parent 99 0 R")}, True),
    "popup-in-list-2": (HIDE, {b"@l": note(b"Popup", b"/Contents(@w)")}, False),
    "popup-of-2": (
        HIDE,
        {b"@a": note(b"Popup", b"/Contents(@w)/Parent @l 0 R"), b"@l": note(b"Text")},
        False,
    ),
    "popup-of-popup": (HIDE, {b"@a": note(b"Popup", b"/Contents(@w)/Parent @a 0 R")}, False),
    "popup-named-by-2": (
        HIDE,
        {b"@a": note(b"Popup", b"/Contents(@w)"), b"@l": note(b"Text", b"/Popup @a 0 R")},
        False,
    ),
    "popup-named-by-1-and-2": (
        b"/Popup @a 0 R",
        {b"@a": note(b"Popup", b"/Contents(@w)"), b"@l": note(b"Text", b"/Popup @a 0 R")},
        True,
    ),
    "popup-with-its-note": (
        HIDE,
        {b"@a": note(b"Popup", b"/Contents(@w)/Parent<</Type/Annot/Subtype/Text>>")},
        False,
    ),
    "popup-with-its-note-of-1": (
        b"/Popup @a 0 R",
        {b"@a": note(b"Popup", b"/Contents(@w)/Parent<</Type/Annot/Subtype/Text>>")},
        True,
    ),
    "second-widget": (
        HIDE,
        {
            b"@a": note(b"Widget", b"/TU(@w)/Parent @b 0 R"),
            b"@b": b"<</FT/Tx/T(two)/V(@w)/Kids[@a 0 R @l 0 R]>>",
            b"@l": note(b"Widget", b"/Parent @b 0 R"),
        },
        False,
    ),
    "article": (
        THREAD,
        {b"@a": TITLE, b"@b": PART % (b"@c", b"@c", 3), b"@c": PART % (b"@b", b"@b", 5)},
        False,
    ),
    "article-on-2": (
        THREAD,
        {b"@a": TITLE, b"@b": PART % (b"@c", b"@c", 3), b"@c": PART % (b"@b", b"@b", 4)},
        False,
    ),
    "structure": (
        b"/A<</S/GoTo/D[4 0 R/Fit]/SD[@a 0 R/Fit]>>",
        {b"@a": b"<</Type/StructElem/S/P/P @b 0 R/Alt(@w)>>", b"@b": b"<</Type/StructTreeRoot>>"},
        False,
    ),
    "field": (b"/A<</S/ResetForm/Fields[@a 0 R]>>", {b"@a": b"<</FT/Tx/T(f)/V(@w)>>"}, False),
    "template": (
        b"/A<</S/GoTo/D[@a 0 R/Fit]>>",
        {b"@a": b"<</Type/Template/MediaBox[0 0 9 9]/PieceInfo<</A(@w)>>>>"},
        False,
    ),
}
NO_PAGE_WORD: Final = {
    name: f"UNLISTED{index:02}{name.replace('-', '').upper()}"
    for index, name in enumerate(ON_NO_PAGE)
}


def one_file_with_unlisted_things() -> bytes:
    objects: Objects = {}
    notes = listed = b""
    for index, (name, (entry, things, _)) in enumerate(ON_NO_PAGE.items()):
        first = 100 + 10 * index
        numbers = {b"@a": first, b"@b": first + 1, b"@c": first + 2, b"@l": first + 3}
        if things.keys() == {b"@l"}:
            numbers[b"@a"] = numbers[b"@l"]
        for number, body in ((first + 9, link(entry)), *((numbers[n], things[n]) for n in things)):
            filled = body.replace(b"@w", NO_PAGE_WORD[name].encode())
            for at, value in numbers.items():
                filled = filled.replace(at, b"%d" % value)
            objects[number] = filled
        notes += b"%d 0 R " % (first + 9)
        listed += b"%d 0 R " % numbers[b"@l"] if b"@l" in things else b""
    objects[4] = page(7, b"/Annots[%s]" % listed)
    return three_pages(b"/Annots[%s]" % notes, objects)


@pytest.mark.parametrize(
    ("line", "every_page"),
    [
        ("rotate IN --pages 1 --angle 90 -O OUT", True),
        ("reorder IN --pages 3,1,2 -O OUT", True),
        ("watermark IN --text x -O OUT", True),
        ("stamp IN --from PLAIN -O OUT", True),
        ("extract IN --pages all -O OUT", True),
        ("merge IN PLAIN -O OUT", True),
        ("extract IN --pages 1,3 -O OUT", False),
        ("delete IN --pages 2 -O OUT", False),
    ],
    ids=["rotate", "reorder", "watermark", "stamp", "extract-all", "merge", "extract", "delete"],
)
def test_what_a_page_names_and_no_page_lists(line: str, every_page: bool, tmp_path: Path) -> None:
    """With all pages, all of it is written, and otherwise what is not a part of page 2."""
    names = {"IN": tmp_path / "in.pdf", "OUT": tmp_path / "out.pdf", "PLAIN": tmp_path / "p.pdf"}
    names["IN"].write_bytes(one_file_with_unlisted_things())
    names["PLAIN"].write_bytes(plain())
    result = run_cli(*(str(names.get(part, part)) for part in line.split()))
    assert result.returncode == 0, result.stderr
    words_of = {word: name for name, word in NO_PAGE_WORD.items()}
    found = remanence.scan(names["OUT"], list(words_of), "").decoded_hits
    expected = {name for name, (_, _, alone) in ON_NO_PAGE.items() if every_page or alone}
    assert {words_of[word] for word in found} == expected
    with pikepdf.open(names["OUT"]) as pdf:
        pages = [o for o in pdf.objects if isinstance(o, pikepdf.Dictionary) and "/MediaBox" in o]
        assert len(pages) == len(pdf.pages) + every_page  # the template is the one that is more


@pytest.mark.parametrize(
    "line",
    [
        "extract IN --pages 1 -O OUT",
        "extract IN --pages all -O OUT",
        "delete IN --pages 2 -O OUT",
        "split IN --every 200 --out-dir PARTS",
        "merge IN PLAIN -O OUT",
        "rotate IN --pages 1 --angle 90 -O OUT",
        "reorder IN --pages 2,1 -O OUT",
        "watermark IN --text x -O OUT",
        "stamp IN --from PLAIN -O OUT",
        "stamp PLAIN --from IN -O OUT",
    ],
    ids=lambda line: line.split(" -")[0].replace(" ", "-"),
)
def test_many_pages_that_link_to_each_other(line: str, tmp_path: Path) -> None:
    count = 400
    kids = b" ".join(b"%d 0 R" % (10 + n) for n in range(count))
    objects: Objects = {
        1: b"<</Type/Catalog/Pages 2 0 R>>",
        2: b"<</Type/Pages/Kids[%s]/Count %d>>" % (kids, count),
        8: words("LINKED"),
        9: FONT,
    }
    for n in range(count):
        target = link(b"/Dest[%d 0 R/Fit]" % (10 + (n + 1) % count))
        objects[10 + n] = page(8, b"/Annots[%s]" % target)
    names = {name: tmp_path / name for name in ("IN", "OUT", "PLAIN", "PARTS")}
    names["IN"].write_bytes(build(objects))
    names["PLAIN"].write_bytes(plain())
    result = run_cli(*(str(names.get(part, part)) for part in line.split()))
    assert result.returncode == 0, result.stderr


def unused(path: Path) -> list[str]:
    """The objects that nothing in the file refers to. The tables of the file do not count."""
    with pikepdf.open(path) as document:
        seen: set[tuple[int, int]] = set()
        waiting: list[Any] = [document.trailer]
        while waiting:
            node = waiting.pop()
            if isinstance(node, pikepdf.Object) and node.is_indirect:
                if node.objgen in seen:
                    continue
                seen.add(node.objgen)
            if isinstance(node, (pikepdf.Dictionary, pikepdf.Stream)):
                waiting.extend(node.values())
            elif isinstance(node, pikepdf.Array):
                waiting.extend(node)
        return [
            node.unparse(resolved=True).decode("latin-1")
            for node in document.objects
            if isinstance(node, pikepdf.Object) and node.objgen not in seen
            if not (isinstance(node, pikepdf.Stream) and node.get("/Type") in ("/XRef", "/ObjStm"))
        ]


@pytest.mark.parametrize("line", ["watermark IN --text x -O OUT", "stamp IN --from PLAIN -O OUT"])
def test_a_mark_on_linked_pages_leaves_no_unused_object(line: str, tmp_path: Path) -> None:
    """An unused object only makes the file larger."""
    objects: Objects = {
        1: b"<</Type/Catalog/Pages 2 0 R>>",
        2: b"<</Type/Pages/Kids[3 0 R 4 0 R]/Count 2>>",
        3: page(5, b"/Annots[%s]" % link(b"/Dest[4 0 R/Fit]")),
        4: page(6, b"/Annots[%s]" % link(b"/Dest[3 0 R/Fit]")),
        5: words("Page 1"),
        6: words("Page 2"),
        9: FONT,
    }
    names = {name: tmp_path / name for name in ("IN", "OUT", "PLAIN")}
    names["IN"].write_bytes(build(objects))
    names["PLAIN"].write_bytes(plain())
    result = run_cli(*(str(names.get(part, part)) for part in line.split()))
    assert result.returncode == 0, result.stderr
    with pikepdf.open(names["OUT"]) as document:
        first, second = (each.obj for each in document.pages)
        assert first.Annots[0].Dest[0].objgen == second.objgen
        assert second.Annots[0].Dest[0].objgen == first.objgen
    assert unused(names["OUT"]) == []


def test_a_part_of_the_document_is_known_by_its_type(tmp_path: Path) -> None:
    """Page 1 names each by private data. Of these, only the last has a type that is not known."""
    types = b"Catalog Outlines Pages Template Thread Bead StructTreeRoot StructElem MCR OBJR DPart"
    names = [*types.split(), b"DPartRoot", b"Own"]
    objects = {20 + i: b"<</Type/%s/Own(OF%s)>>" % (n, n.upper()) for i, n in enumerate(names)}
    named = b" ".join(b"%d 0 R" % number for number in objects)
    path = tmp_path / "in.pdf"
    path.write_bytes(three_pages(b"/PieceInfo<</App<</Private[%s]>>>>" % named, objects))
    (tmp_path / "out.pdf").write_bytes(picked(path, 1))
    every = [f"OF{name.decode().upper()}" for name in names]
    assert set(remanence.scan(path, every, "").decoded_hits) == set(every)
    assert set(remanence.scan(tmp_path / "out.pdf", every, "").decoded_hits) == {"OFOWN"}


def test_in_doubt_a_note_that_no_page_lists_is_left_out(tmp_path: Path) -> None:
    """Damaged: the list of page 2 cannot be read, so the note could be in it."""
    things = {20: link(b"/A<</S/Rendition/AN 21 0 R>>"), 21: note(b"Screen", b"/T(UNSURE)")}
    path = tmp_path / "in.pdf"
    for entry, stays in ((b"/Annots[]", True), (b"/Annots 22 0 R", False)):
        broken: Objects = {4: page(7, entry), 22: b"[21 0 R <</A"}
        path.write_bytes(three_pages(b"/Annots[20 0 R]", things | broken))
        (tmp_path / "out.pdf").write_bytes(picked(path, 1))
        assert bool(remanence.scan(tmp_path / "out.pdf", ["UNSURE"], "").decoded_hits) is stays


def told(source: bytes) -> list[Any]:
    """Each page as nested values, without object numbers; a page is its place in the file."""
    with pikepdf.open(io.BytesIO(source)) as pdf:
        place = {sheet.obj.objgen: f"page {i}" for i, sheet in enumerate(pdf.pages, 1)}

        def tell(node: Any, path: tuple[Any, ...] = (), top: bool = False) -> Any:
            if isinstance(node, pikepdf.Object) and node.is_indirect and not top:
                if node.objgen in place or node.objgen in path:
                    return place.get(node.objgen, "above")
                path = (*path, node.objgen)
            if isinstance(node, pikepdf.Array):
                return [tell(value, path) for value in node]
            if not isinstance(node, (pikepdf.Dictionary, pikepdf.Stream)):
                return str(node)
            values = {k: tell(v, path) for k, v in node.items() if k not in ("/Parent", "/Length")}
            return [node.read_bytes(), values] if isinstance(node, pikepdf.Stream) else values

        return [tell(sheet.obj, top=True) for sheet in pdf.pages]


def look(source: bytes, index: int) -> tuple[bytes, str]:
    sheet = pypdfium2.PdfDocument(source)[index]
    return bytes(sheet.render(scale=0.5).buffer), sheet.get_textpage().get_text_range()


def picked(source: Path, *numbers: int) -> bytes:
    """The pages, as `extract`, `delete`, `split` and `merge` write them."""
    adapter, out = pypdf_structure.ADAPTER, io.BytesIO()
    with adapter.open_document(source) as document:
        writer = adapter.new_writer()
        writer.append_pages(document, numbers)
        writer.write(out)
    return out.getvalue()


@pytest.mark.parametrize("case", KEPT)
def test_a_picked_page_has_its_notes_forms_and_data(case: str, tmp_path: Path) -> None:
    source = three_pages(*KEPT[case])
    (tmp_path / "in.pdf").write_bytes(source)
    for numbers in ((1,), (3, 1), (1, 1)):
        out = picked(tmp_path / "in.pdf", *numbers)
        for index, number in enumerate(numbers):
            own_page = f"'page {numbers.index(number) + 1}'"
            after = str(told(out)[index]).replace(own_page, f"'page {number}'")
            assert after == str(told(source)[number - 1]), numbers
            assert look(out, index) == look(source, number - 1)


FORM: Final = b"/Type/XObject/Subtype/Form/BBox[0 0 612 792]"


@pytest.mark.parametrize("kind", [b"/Page", b"/Pagination", b"/Layout", b"(/Page)"])
def test_the_properties_of_marked_content_stay(kind: bytes, tmp_path: Path) -> None:
    """They can have any entries. The type of what is beside the text can be `/Page`."""
    form = FORM + b"/Resources<</Properties<</P2 23 0 R>>>>"
    lists = b"/Resources<</Font 21 0 R/Properties<</P1 20 0 R>>/XObject<</Fm 22 0 R>>>>"
    own = b"<</Type%s/BBox[0 0 9 9]/T(own)/Kids[1]/Count 1/S/P/P<</K[]>>>>" % kind
    objects = {
        6: stream(b"/Artifact /P1 BDC 0 0 9 9 re f EMC /Fm Do"),
        20: own,
        21: b"<</F1 9 0 R>>",
        22: stream(b"/Artifact /P2 BDC 0 0 9 9 re f EMC", form),
        23: b"<</Type%s/BBox[0 0 9 9]/Own(form)>>" % kind,
    }
    old = b"/Resources<</Font<</F1 9 0 R>>>>"
    path = tmp_path / "in.pdf"
    path.write_bytes(source := three_pages(b"", objects).replace(old, lists, 1).ljust(1))
    assert told(picked(path, 1))[0] == told(source)[0]


@pytest.mark.parametrize("line", ["extract IN --pages 1 -O OUT", "delete IN --pages 2 -O OUT"])
def test_own_entries_of_the_document_stay(line: str, tmp_path: Path) -> None:
    """`/Info` can have entries with any names and values."""
    own = b"<</Title(own)/FT(text)/T(text)/Type(/Page)/S/Own/P<</K 1>>/Kids[(a)]/Count 1/N 21 0 R"
    own += b"/Area<</Rect[0 0 9 9]/Own(e)>>/Spot 22 0 R/MediaBox[0 0 9 9]>>"
    more = b"<</FT/Tx/T(b)/Kids[(c)]/Count 1/S/Own/P<</K[]>>/N<<>>/V<<>>/R[0 0 9 9]/Own(d)>>"
    source = three_pages(b"", {20: own, 21: more, 22: b"<</Rect[0 0 9 9]/Own(f)>>"})
    names = {"IN": tmp_path / "in.pdf", "OUT": tmp_path / "out.pdf"}
    names["IN"].write_bytes(source.replace(b"/Root 1 0 R", b"/Root 1 0 R/Info 20 0 R"))
    result = run_cli(*(str(names.get(part, part)) for part in line.split()))
    assert result.returncode == 0, result.stderr
    with pikepdf.open(names["OUT"]) as pdf:
        info = pdf.trailer.Info
        assert {"/Title", "/FT", "/T", "/Type", "/S", "/P", "/Kids", "/Count"} <= set(info.keys())
        assert all(isinstance(value, pikepdf.String) for value in (info.FT, info.Type))
        assert {"/FT", "/T", "/Kids", "/Own", "/N", "/V", "/R"} <= set(info.N.keys())
        assert [str(info.Area.Own), str(info.Spot.Own)] == ["e", "f"]


OWN: Final = b"<</Title(own)/Own 21 0 R>>"
#: What `/Info` is, what page 2 has beside its text, and the objects from 21 on.
INFO: Final[dict[str, tuple[bytes, bytes, list[bytes]]]] = {
    "note-by-its-page": (OWN, b"", [b"<</Rect[0 0 9 9]/P 4 0 R/Own(OFTWO)>>"]),
    "note-by-the-list": (OWN, b"/Annots[21 0 R]", [b"<</Own(OFTWO)>>"]),
    "field": (
        OWN,
        b"/Annots[22 0 R]",
        [b"<</FT/Tx/T(f)/V(OFTWO)/Kids[22 0 R]>>", note(b"Widget", b"/Parent 21 0 R")],
    ),
    "page-without-type": (OWN, b"", [b"<</MediaBox[0 0 9 9]/Contents 22 0 R>>", words("OFTWO")]),
    "a-note-itself": (
        note(b"Text", b"/P 4 0 R/Title(own)/Contents(OFTWO)"),
        b"/Annots[20 0 R]",
        [],
    ),
}


@pytest.mark.parametrize("case", INFO)
def test_an_entry_of_the_document_can_belong_to_a_page(case: str, tmp_path: Path) -> None:
    info, beside, things = INFO[case]
    objects = {4: page(7, beside), 20: info, **dict(enumerate(things, 21))}
    source = three_pages(b"", objects).replace(b"/Root 1 0 R", b"/Root 1 0 R/Info 20 0 R")
    path, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    path.write_bytes(source)
    for numbers, stays in (((1, 2, 3), True), ((1, 3), False)):
        out.write_bytes(picked(path, *numbers))
        found = remanence.scan(out, ["OFTWO"], "").decoded_hits
        assert bool(found) is stays
        if case != "a-note-itself":
            assert pypdf.PdfReader(out).metadata.title == "own"


#: Known by the first element of a list. `@x` and `@y` are that element. Page 1 has the last one.
BY_A_LIST: Final[dict[int, bytes]] = {
    21: b"<</Subtype/Text/Rect[@x 0 9 9]/P 4 0 R/Contents(OFNOTE)>>",
    22: b"<</Subtype/Widget/Rect[@x 0 9 9]/V(OFVALUE)/P 4 0 R>>",
    23: b"<</F 24 0 R/I<</Title(OFTHREAD)>>>>",
    24: b"<</N 24 0 R/V 24 0 R/P 4 0 R/R[@x 0 9 9]>>",
    25: b"<</MediaBox[@x 0 9 9]/Own(OFPAGE)>>",
    26: b"<</DParts[@y]/DPM<</Own(OFPART)>>>>",
    27: b"<</Subtype/Text/Rect[@x 0 9 9]/P 4 0 R/Contents(OFINFO)>>",
    29: b"<</Subtype/Text/Rect[@x 0 9 9]/P 3 0 R/Contents(OFPAGE1)>>",
}


@pytest.mark.parametrize(
    ("number", "group"),
    [(b"0", b"[28 0 R]"), (b"35 0 R", b"36 0 R")],
    ids=["written-there", "an-object"],
)
def test_the_first_element_of_a_list(number: bytes, group: bytes, tmp_path: Path) -> None:
    """A rectangle is known by its first number, which can be an object of its own."""
    things = {n: b.replace(b"@x", number).replace(b"@y", group) for n, b in BY_A_LIST.items()}
    objects = things | {
        4: page(7, b"/Annots[21 0 R 22 0 R]"),
        20: b"<</Title(own)/Own 27 0 R>>",
        28: b"<</Start 4 0 R>>",
        35: b"0",
        36: b"[28 0 R]",
    }
    named = b"/PieceInfo<</App<</Private[21 0 R 22 0 R 23 0 R 25 0 R 26 0 R]>>>>"
    source = three_pages(b"/Annots[29 0 R]" + named, objects).replace(
        b"/Root 1 0 R", b"/Root 1 0 R/Info 20 0 R"
    )
    path, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    path.write_bytes(source)
    every = ["OFNOTE", "OFVALUE", "OFTHREAD", "OFPAGE", "OFPART", "OFINFO", "OFPAGE1"]
    for numbers, found in (((1, 2, 3), every), ((1, 3), ["OFPAGE1"])):
        out.write_bytes(picked(path, *numbers))
        with pikepdf.open(out) as document:  # `remanence` does not take a number as an object
            values = [node for node in document.objects if isinstance(node, pikepdf.Object)]
            text = b" ".join(node.unparse(resolved=True) for node in values)
        assert [word for word in every if b"(%s)" % word.encode() in text] == found
        assert pypdf.PdfReader(out).metadata.title == "own"


@pytest.mark.parametrize("kind", ["note", "field"])
def test_an_element_that_cannot_be_read(kind: str, tmp_path: Path) -> None:
    """The error is that of the object itself, and only a copy of the list needs the object."""
    things: dict[str, bytes] = {
        "note": b"<</Subtype/Text/Rect[35 0 R 0 9 9]/P 4 0 R>>",
        "field": b"<</Subtype/Widget/Rect[35 0 R 0 9 9]/P 4 0 R/FT/Tx/T(f)>>",
    }
    path, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    path.write_bytes(three_pages(b"/Own 21 0 R", {21: things[kind], 35: b"}"}))
    result = run_cli("extract", str(path), "--pages", "1", "-O", str(out))
    if kind == "note":
        assert result.returncode == 1
        assert "Invalid Elementary Object" in result.stdout + result.stderr
        assert not out.exists()
    else:
        assert result.returncode == 0, result.stderr


def test_a_page_whose_type_is_an_object(tmp_path: Path) -> None:
    objects = {
        4: b"<</Type 35 0 R/MediaBox[0 0 612 792]>>",
        21: b"<</S/P/Pg 4 0 R/ActualText(OFTWO)>>",
        35: b"/Page",
    }
    path, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    path.write_bytes(three_pages(b"/PieceInfo<</App<</Private 21 0 R>>>>", objects))
    out.write_bytes(picked(path, 1, 3))
    assert set(remanence.scan(path, ["OFTWO"], "").decoded_hits) == {"OFTWO"}
    assert not remanence.scan(out, ["OFTWO"], "").decoded_hits


@pytest.mark.parametrize("numbers", ["1,1,1", "3,1,3,1"])
def test_a_page_that_is_picked_again_counts_once(numbers: str, tmp_path: Path) -> None:
    """As many picks as the document has pages are not all its pages."""
    reply, answered = b"/IRT 21 0 R/Contents(REPLY)", b"/P 4 0 R/Contents(ANSWERED)"
    objects = {4: page(7, b"/Annots[21 0 R]"), 20: note(b"Text", reply)}
    path, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    path.write_bytes(three_pages(b"/Annots[20 0 R]", objects | {21: note(b"Text", answered)}))
    result = run_cli("extract", str(path), "--pages", numbers, "-O", str(out))
    assert result.returncode == 0, result.stderr
    assert len(pypdf.PdfReader(out).pages) == len(numbers.split(","))
    assert set(remanence.scan(out, ["REPLY", "ANSWERED"], "").decoded_hits) == {"REPLY"}


@pytest.mark.parametrize("form", ["/Dest[%d 0 R/Fit]", "/A<</S/GoTo/D[%d 0 R/Fit]>>"])
def test_links_lead_to_their_page_or_nowhere(form: str, tmp_path: Path) -> None:
    objects = {20 + n: link((form % n).encode()) for n in (3, 4, 5)}
    objects[5] = page(8, b"/Annots[24 0 R 23 0 R]")
    path = tmp_path / "in.pdf"
    path.write_bytes(three_pages(b"/Annots[23 0 R 24 0 R 25 0 R]", objects))
    #: picked pages -> where the links of page 1 and page 3 lead, by place in the output
    for numbers, first, last in (
        ((1, 3), ["page 1", "None", "page 2"], ["None", "page 1"]),
        ((3, 1), ["page 2", "None", "page 1"], ["None", "page 2"]),
        ((1, 1, 3), ["page 2", "None", "page 3"], ["None", "page 2"]),
        ((1,), ["page 1", "None", "None"], []),
    ):
        pages = told(picked(path, *numbers))
        for number, wanted in ((1, first), (3, last)):
            if wanted:
                found = pages[numbers.index(number)]["/Annots"]
                places = [(entry.get("/Dest") or entry["/A"]["/D"])[0] for entry in found]
                assert places == wanted, numbers


def test_nothing_is_said_about_a_link_that_leads_nowhere(tmp_path: Path) -> None:
    path, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    path.write_bytes(three_pages(b"/Annots[20 0 R]", {20: link(b"/Dest[4 0 R/Fit]")}))
    result = run_cli("extract", str(path), "--pages", "1", "-O", str(out), "-o", "json")
    assert (result.returncode, result.stderr) == (0, "")
    assert pypdf.PdfReader(out).pages[0]["/Annots"][0]["/Subtype"] == "/Link"


def test_the_open_document_is_as_it_was(tmp_path: Path) -> None:
    """Pages 1 and 3 have their `/Resources` from the page tree, and there it is page 2."""
    path = tmp_path / "in.pdf"
    objects = {2: b"<</Type/Pages/Kids[3 0 R 4 0 R 5 0 R]/Count 3/Resources 4 0 R>>"}
    old = b"/Resources<</Font<</F1 9 0 R>>>>"
    path.write_bytes(three_pages(b"", objects).replace(old, b""))
    adapter = pypdf_structure.ADAPTER
    with adapter.open_document(path) as document:
        reader = document._open_reader
        before = [page.raw_get("/Resources") for page in reader.pages]
        writer = adapter.new_writer()
        writer.append_pages(document, [1, 3, 1])
        after = [page.raw_get("/Resources") for page in reader.pages]
        assert all(new is old for new, old in zip(after, before, strict=True))
        assert "/Contents" in reader.get_object(4)
        assert [page["/Resources"] for page in writer._writer.pages] == [{}, {}, {}]


def test_all_pages_of_a_document_are_appended_in_one_call(tmp_path: Path) -> None:
    path = tmp_path / "in.pdf"
    path.write_bytes(plain())
    adapter = pypdf_structure.ADAPTER
    with adapter.open_document(path) as document:
        writer = adapter.new_writer()
        writer.append_pages(document, [1])
        with pytest.raises(ValueError, match="in one call"):
            writer.append_pages(document, [1])


@pytest.mark.parametrize(
    "line",
    [
        "merge IN IN IN:1 IN:2 -O OUT",
        "stamp IN --from IN -O OUT",
        "extract IN --pages 1,1,2 -O OUT",
        "split IN --each-page --out-dir OUT",
        "reorder IN --pages 2,3,1 -O OUT",
    ],
    ids=lambda line: line.split()[0],
)
def test_each_command_appends_a_document_once(line: str, tmp_path: Path) -> None:
    names = {"IN": tmp_path / "in.pdf", "IN:1": f"{tmp_path}/in.pdf:1", "OUT": tmp_path / "out.pdf"}
    names["IN:2"] = f"{tmp_path}/in.pdf:2"
    (tmp_path / "in.pdf").write_bytes(three_pages(b"", {}))
    result = run_cli(*(str(names.get(part, part)) for part in line.split()))
    assert result.returncode == 0, result.stderr
