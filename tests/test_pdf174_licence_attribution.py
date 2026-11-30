"""PDF-174 -- the website licence attribution matches NOTICE, and the tagline scope
matches the README.

The home page said "pikepdf bundles libqpdf under MPL-2.0", which attributes
MPL-2.0 to libqpdf; NOTICE says pikepdf is MPL-2.0 and the libqpdf it bundles is
Apache-2.0. These source-tier arms read the facts from NOTICE and the generated
inventory, never from a literal of their own, and each has a companion that
proves the arm can fail. The built-page arm lives in tests/test_website_i18n.py.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Final

REPO_ROOT: Final[Path] = Path(__file__).resolve().parent.parent
SITE: Final[Path] = REPO_ROOT / "website"
NOTICE_FILE: Final[Path] = REPO_ROOT / "NOTICE"
README_FILE: Final[Path] = REPO_ROOT / "README.md"
INVENTORY: Final[Path] = SITE / "src" / "data" / "licenses.json"
SUMMARY_ASTRO: Final[Path] = SITE / "src" / "components" / "LicenseSummary.astro"
HERO_ASTRO: Final[Path] = SITE / "src" / "components" / "Hero.astro"

NOTICE_PIKEPDF_LINE: Final[re.Pattern[str]] = re.compile(
    r"(?m)^\s*pikepdf\s+(?P<pk>\S+)\s+\(bundles libqpdf, (?P<lq>[^)]+)\)"
)
RETIRED_ATTRIBUTION: Final[re.Pattern[str]] = re.compile(
    r"(?i)\b(bundles|incluye)\s+libqpdf\s+(under|bajo)\b"
)
RETIRED_SCOPE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\bevery\s+common\s+PDF\s+chore\b|\btodas\s+las\s+tareas\s+comunes\s+de\s+PDF\b"
)

BASE_PIKEPDF_A_EN: Final[str] = " bundles libqpdf under "
BASE_PIKEPDF_A_ES: Final[str] = " incluye libqpdf bajo "
BASE_TAGLINE_EN: Final[str] = (
    "Every common PDF chore. One safe CLI. Apache-2.0. MPL-2.0 dependency disclosed."
)
BASE_TAGLINE_ES: Final[str] = (
    "Todas las tareas comunes de PDF. Una sola CLI segura. Apache-2.0. "
    "Dependencia MPL-2.0 declarada."
)
README_SCOPE: Final[str] = "for the common PDF chores"


def _pick_values(text: str, key: str) -> list[str]:
    """Every single-quoted value of `key:` in file order (EN then ES)."""
    found = re.findall(rf"(?m)^\s*{re.escape(key)}:\s*\n?\s*'([^']*)',?\s*$", text)
    assert len(found) == 2, f"expected exactly two {key!r} values, found {len(found)}"
    return found


def _expected_b(lq: str) -> tuple[str, str]:
    en = (
        ", which is copyleft file by file. The libqpdf library it bundles is "
        f"{lq}. pikepdf is used unmodified, as a dependency, which is what makes it "
        "Apache-compatible. It is documented in "
    )
    es = (
        ": copyleft a nivel de archivo. La biblioteca libqpdf que incluye es "
        f"{lq}. pikepdf se usa sin modificar como dependencia y es compatible con "
        "Apache sobre esa base. Est\\u00e1 documentado en "
    )
    return en, es


def _attribution_violations(
    a_values: list[str], b_values: list[str], pk: str, lq: str
) -> list[str]:
    problems: list[str] = []
    if pk == lq:
        problems.append("pikepdf and libqpdf carry the same licence")
    if a_values != [" is licensed under ", " tiene licencia "]:
        problems.append(f"pikepdfA values are {a_values!r}")
    if b_values != list(_expected_b(lq)):
        problems.append("pikepdfB values do not name the libqpdf licence NOTICE gives")
    return problems


def _scope_violations(hero_en: str, readme: str) -> list[str]:
    problems: list[str] = []
    if README_SCOPE not in readme:
        problems.append("the README does not state the common-chores scope")
    wanted = README_SCOPE[len("for t") :]
    if not hero_en.startswith("T" + wanted + "."):
        problems.append("the Hero EN tagline does not open with the README scope")
    return problems


def _inventory_licence(name: str) -> str:
    rows = json.loads(INVENTORY.read_text(encoding="utf-8"))
    hits = [r["License"] for r in rows if re.sub(r"[-_.]+", "-", r["Name"]).lower() == name]
    assert len(hits) == 1
    return hits[0]


def _notice_pair() -> tuple[str, str]:
    found = NOTICE_PIKEPDF_LINE.search(NOTICE_FILE.read_text(encoding="utf-8"))
    assert found is not None, "NOTICE no longer states the pikepdf/libqpdf attribution"
    return found.group("pk"), found.group("lq")


def test_the_licence_section_attributes_as_notice_does() -> None:
    notice_pk, notice_lq = _notice_pair()
    assert notice_pk == _inventory_licence("pikepdf")
    summary_en = SUMMARY_ASTRO.read_text(encoding="utf-8")
    a_values = _pick_values(summary_en, "pikepdfA")
    b_values = _pick_values(summary_en, "pikepdfB")
    assert _attribution_violations(a_values, b_values, notice_pk, notice_lq) == []
    assert "{pikepdf.License}" in summary_en


def test_the_notice_attribution_arm_can_fail() -> None:
    notice_pk, notice_lq = _notice_pair()
    real_a = [" is licensed under ", " tiene licencia "]
    real_b = list(_expected_b(notice_lq))
    base_a = [BASE_PIKEPDF_A_EN, BASE_PIKEPDF_A_ES]
    assert _attribution_violations(base_a, real_b, notice_pk, notice_lq)
    assert _attribution_violations(real_a, real_b, notice_pk, "MPL-2.0")
    assert NOTICE_PIKEPDF_LINE.search("  pikepdf               MPL-2.0") is None


def test_no_website_surface_carries_the_retired_attribution() -> None:
    files = [
        *SITE.glob("src/**/*.astro"),
        *SITE.glob("src/**/*.ts"),
        *SITE.glob("scripts/*.py"),
        SITE / "README.md",
    ]
    hits = [
        str(p.relative_to(REPO_ROOT))
        for p in sorted(files)
        if RETIRED_ATTRIBUTION.search(p.read_text(encoding="utf-8"))
    ]
    assert hits == []


def test_the_retired_attribution_arm_can_fail() -> None:
    assert RETIRED_ATTRIBUTION.search("pikepdf" + BASE_PIKEPDF_A_EN + "MPL-2.0")
    assert RETIRED_ATTRIBUTION.search("pikepdf" + BASE_PIKEPDF_A_ES + "MPL-2.0")
    for new_b in _expected_b("Apache-2.0"):
        assert RETIRED_ATTRIBUTION.search(new_b) is None


def test_no_website_surface_carries_the_retired_scope_phrase() -> None:
    files = [
        *SITE.glob("src/**/*.astro"),
        *SITE.glob("src/**/*.ts"),
        *SITE.glob("scripts/*.py"),
        SITE / "package.json",
        SITE / "README.md",
        README_FILE,
        REPO_ROOT / "docs" / "social" / "generate-social-preview.py",
    ]
    hits = [
        str(p.relative_to(REPO_ROOT))
        for p in sorted(files)
        if RETIRED_SCOPE.search(p.read_text(encoding="utf-8"))
    ]
    assert hits == []


def test_the_retired_scope_arm_can_fail() -> None:
    assert RETIRED_SCOPE.search(BASE_TAGLINE_EN)
    assert RETIRED_SCOPE.search(BASE_TAGLINE_ES)
    new_en = BASE_TAGLINE_EN.replace("Every common PDF chore", "The common PDF chores")
    new_es = BASE_TAGLINE_ES.replace("Todas las tareas", "Las tareas")
    assert RETIRED_SCOPE.search(new_en) is None
    assert RETIRED_SCOPE.search(new_es) is None


def test_the_tagline_scope_matches_the_readme() -> None:
    hero_en = _pick_values(HERO_ASTRO.read_text(encoding="utf-8"), "tagline")[0]
    readme = README_FILE.read_text(encoding="utf-8")
    assert _scope_violations(hero_en, readme) == []


def test_the_tagline_scope_arm_can_fail() -> None:
    hero_en = _pick_values(HERO_ASTRO.read_text(encoding="utf-8"), "tagline")[0]
    readme = README_FILE.read_text(encoding="utf-8")
    assert _scope_violations(BASE_TAGLINE_EN, readme)
    assert _scope_violations(hero_en, "no such phrase")
