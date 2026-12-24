"""Legal structure rules shared by the PDF and DOCX converters.

Text in, structure out: no file format, layout, or Markdown knowledge. Levels are
BÖLÜM/EK=1, MADDE (or "1." in an annex)=2, fıkra (or "2.1." in an annex)=3,
bent=4, alt bent=5. A context maps each open level to its label.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re

# Turkish legislation (mevzuat) markers. Upper-case MADDE only: lower-case "madde"
# is how running text refers to other articles ("25 inci maddesine göre").
TR_SECTION = re.compile(r"[A-ZÇĞİÖŞÜ]+(?:\s+[A-ZÇĞİÖŞÜ]+)?\s+BÖLÜM")
TR_ARTICLE = re.compile(r"((?:(?:GEÇİCİ|EK)\s+)?MADDE\s+\d+(?:/[A-ZÇĞİÖŞÜ])?)\s*[-–—]")
# "EK - I", "EK-III (Değişik:RG-...)", "Ek-1": an annex heading has a line of its own.
TR_ANNEX = re.compile(r"(E[Kk]\s*[-–—]?\s*(?:[IVX]+|\d+(?:/[A-ZÇĞİÖŞÜ])?))(?:\s*\(.*\))?")
# Annex items: "2.1. Bütün", "2.2.4. 29/6/2016 tarihli", "4.4.1 (Değişik", "4.1.3.1.Risk". Never dates or "4.1.1’de".
DECIMAL_ITEM = re.compile(r"(\d{1,2}(?:\.\d{1,2}){1,5})\.?(\s*)(?=[(\"“A-ZÇĞİÖŞÜ]|(?<=\.\s)\d)")
# "Tablo-1: Basınçlı kap ..." names the table that follows it.
TR_TABLE = re.compile(r"Tablo\s*[-–—]?\s*\d+\s*[:.–—-]\s*\S.*", re.IGNORECASE)
# The execution article closes the numbered text; tables and lists after it are not its content.
TR_CLOSING = re.compile(r"(?:\(1\)\s*)?Bu\s+\w+\s+hükümlerini\s.{1,120}\syürütür\.")
INLINE_MARKER = re.compile(
    r"^((?:(?:GEÇİCİ|EK)\s+)?MADDE\s+\d+(?:/[A-ZÇĞİÖŞÜ])?\s*[-–—]"
    r"|\(\d+\)|\d+\.|\d+\)|\([a-z]+\)|[a-zçğıöşü]\))\s+(\S.*)$")


def split_marker(text: str) -> tuple[str, str] | None:
    """Split a leading legal marker from the body that follows it on the same line."""
    match = INLINE_MARKER.match(text)
    return (match.group(1), match.group(2)) if match else None


def in_annex(context: dict[str, str]) -> bool:
    return TR_ANNEX.fullmatch(context.get("1", "")) is not None


def in_turkish_structure(context: dict[str, str]) -> bool:
    return in_annex(context) or "MADDE" in context.get("2", "")


def decimal_item(text: str, context: dict[str, str]) -> re.Match[str] | None:
    """Decimal numbering counts as structure only inside a Turkish article or annex."""
    return DECIMAL_ITEM.match(text) if in_turkish_structure(context) else None


def heading_level(text: str, context: dict[str, str]) -> int | None:
    """Recognize anchored legal markers; never match inline article references."""
    if re.fullmatch(r"(?:CHAPTER|TITLE|PART|ANNEX)\s+[IVXLCDM\d]+(?:\s*[:–—-].*)?",
                    text, re.IGNORECASE):
        return 1
    if TR_SECTION.fullmatch(text) or TR_ANNEX.fullmatch(text):
        return 1
    if re.fullmatch(r"Article\s+\d+(?:\.\d+)*[a-z]?", text, re.IGNORECASE):
        return 2
    if TR_ARTICLE.match(text):
        return 2
    if decimal_item(text, context):
        return 3
    if in_annex(context) and re.match(r"^\d+\.\s+", text):
        return 2
    # Elsewhere "1.1 Definitions" is structure; in Turkish text it may be a date.
    if not in_turkish_structure(context) and re.match(r"^\d+\.\d+(?:\.\d+)*\s+\S", text):
        return min(3, text.split()[0].count(".") + 1)
    if re.match(r"^(?:\(\d+\)|\d+\.)\s+", text):
        return 3
    marker = re.match(r"^\(([a-z]+)\)\s+", text)
    if marker:
        value = marker.group(1)
        if re.fullmatch(r"[ivxlcdm]+", value) and (len(value) > 1 or "4" in context):
            return 5
        return 4
    if re.match(r"^[a-zçğıöşü]\)\s+", text):
        return 4
    if re.match(r"^\d+\)\s+", text):
        return 5 if "4" in context else 4
    return None


@dataclass(frozen=True)
class Marker:
    """One opened structural unit. `title` + body is always the unchanged source text."""
    level: int
    title: str
    body: str | None
    joined: bool = False
    issues: list[str] = field(default_factory=list)


def open_marker(text: str, context: dict[str, str]) -> Marker | None:
    """Recognize the marker that opens `text` and move the context to it."""
    level = heading_level(text, context)
    if level is None:
        return None
    clause = split_marker(text)
    item = decimal_item(text, context)
    if item:
        clause = (text[:item.end()].rstrip(), text[item.end():]) if item.group(2) else None
    title, body = clause if clause else (text, None)
    issues: list[str] = []
    if clause and re.match(r"^\([ivxlcdm]\)$", title):
        issues.append("ambiguous_single_roman_or_letter_marker")
    if title == "1)" and context.get("4") == "k)":
        issues.append("ambiguous_digit_one_or_letter_l_marker")
    for key in list(context):
        if int(key) >= level:
            del context[key]
    article = TR_ARTICLE.match(title)
    annex = TR_ANNEX.fullmatch(title)
    context[str(level)] = (article.group(1) if article else
                           re.sub(r"\s+", "", annex.group(1)) if annex else
                           item.group(1) + "." if item else title)
    first_clause = re.match(r"\(\d+\)(?=\s)", body or "")
    if article and first_clause:
        context["3"] = first_clause.group(0)
    # "4.1.3.1.Risk ...": the marker has no space of its own to split at.
    return Marker(level, title, body, joined=item is not None and body is None, issues=issues)


def close_article(text: str, context: dict[str, str]) -> None:
    """After the execution article, tables and lists no longer belong to an article."""
    article = context.get("2", "")
    if "MADDE" in article and TR_CLOSING.fullmatch(text.removeprefix(article).lstrip(" -–—")):
        for key in [k for k in context if int(k) >= 2]:
            del context[key]


def names_section(text: str) -> bool:
    """BÖLÜM and EK lines are followed by a line that names them."""
    return TR_SECTION.fullmatch(text) is not None or TR_ANNEX.fullmatch(text) is not None


def is_name_text(text: str) -> bool:
    """A short phrase that is neither a marker, a sentence, nor an amendment note."""
    return (re.search(r"[^\W\d_]", text) is not None and len(text.split()) <= 40
            and heading_level(text, {}) is None and DECIMAL_ITEM.match(text) is None
            and not text.startswith("(") and not text.endswith((".", ";", ":", ",")))


def title_label(text: str) -> str:
    """Drop trailing note references ("Konseyi10", "Yürürlük (1) (2)") from the label only."""
    return re.sub(r"(?:\s*\(\d+\)|(?<=[^\W\d_])\d{1,3})+$", "", text)