"""Offline, conservative PDF -> Markdown with a fail-closed evidence pipeline.

No models, network requests, spelling correction, or silent OCR. Run --help.
The original PDF is the authority; text accounting is NOT semantic validation.
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict, dataclass, field
import gzip
import hashlib
import html
import json
import logging
import math
from pathlib import Path
import re
import shutil
import statistics
import sys
from typing import Any, Iterable, TextIO, TypedDict
import unicodedata

import pdfplumber
from pypdf import PdfReader

from legal_structure import (DECIMAL_ITEM, TR_ARTICLE, TR_TABLE, close_article, heading_level,
                             is_name_text, names_section, open_marker, split_marker, title_label)

LOG = logging.getLogger("pdf_ingest")
BOLD_FONT = re.compile(r"bold|black|heavy", re.IGNORECASE)
ITALIC_FONT = re.compile(r"italic|oblique", re.IGNORECASE)
# Printed page numbers: 25, and Turkish consolidated-law forms 11652-1, 11667/11682-1.
PAGE_NUMBER = re.compile(r"\d{1,5}(?:[-/]\d{1,5})*")
TOP_PAGE_NUMBER = "top:<page-number>"
BBox = tuple[float, float, float, float]


class Word(TypedDict):
    """A source token; id is unique within its page."""
    id: int
    text: str
    x0: float
    x1: float
    top: float
    bottom: float


@dataclass(frozen=True)
class Config:
    """Conservative defaults. Coordinates are in PDF points."""
    margin_fraction: float = 0.16
    repetition_fraction: float = 0.60
    line_tolerance: float = 3.0
    render_dpi: int = 110
    table_settings: dict[str, Any] = field(default_factory=dict)


class Style(TypedDict):
    """Typography of one word; used to classify lines, never to change text."""
    size: float
    bold: bool
    italic: bool


@dataclass(frozen=True)
class Layout:
    """Document-wide layout habits learned in the first pass."""
    noise: set[str] = field(default_factory=set)
    body_size: float = 0.0
    first_line_indent: bool = False


@dataclass
class Block:
    """Auditable unit, including source tokens and final Markdown byte range."""
    kind: str
    words: list[Word]
    markdown: str
    bbox: BBox
    context: dict[str, str] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    start: int = 0
    end: int = 0


def sha256(path: Path) -> str:
    """Hash an artifact without loading it into RAM."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for part in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(part)
    return digest.hexdigest()


def dump_line(stream: TextIO, value: Any) -> None:
    """Append one UTF-8 JSON record (no non-finite coordinates)."""
    stream.write(json.dumps(value, ensure_ascii=False, allow_nan=False) + "\n")


def canonical(text: str) -> str:
    """Normalize whitespace only; never rewrite spelling or punctuation."""
    return " ".join(text.split())


def character_counts(text: str) -> Counter[str]:
    """Independent-parser comparison only; NFKC is NOT applied to output."""
    return Counter(c for c in unicodedata.normalize("NFKC", text) if not c.isspace())


def escape_text(text: str) -> str:
    """Prevent source content from becoming Markdown/HTML syntax."""
    text = html.escape(canonical(text), quote=False)
    text = re.sub(r"([\\`*_\[\]#|])", r"\\\1", text)
    text = re.sub(r"^(\s*)([-+])(?=\s)", r"\1\\\2", text)
    return re.sub(r"^(\s*\d+)\.(?=\s)", r"\1\\.", text)


def unescape_text(text: str) -> str:
    """Inverse of our emitter, used for strict serialized-content checks."""
    return html.unescape(re.sub(r"\\([\\`*_{}\[\]()#+.!|~>-])", r"\1", text))


def bounds(words: list[Word]) -> BBox:
    return (min(w["x0"] for w in words), min(w["top"] for w in words),
            max(w["x1"] for w in words), max(w["bottom"] for w in words))


def inside(word: Word, bbox: BBox) -> bool:
    x = (word["x0"] + word["x1"]) / 2
    y = (word["top"] + word["bottom"]) / 2
    return bbox[0] <= x < bbox[2] and bbox[1] <= y < bbox[3]


def lines_of(words: Iterable[Word], tolerance: float) -> list[list[Word]]:
    """Group physical lines by baseline; preserve left-to-right token order."""
    lines: list[list[Word]] = []
    for word in sorted(words, key=lambda w: (w["bottom"], w["x0"], w["id"])):
        overlap = 0.0
        if lines:
            top = statistics.median(w["top"] for w in lines[-1])
            bottom = statistics.median(w["bottom"] for w in lines[-1])
            overlap = max(0.0, min(bottom, word["bottom"]) - max(top, word["top"]))
            minimum_height = max(0.01, min(bottom-top, word["bottom"]-word["top"]))
        if lines and (abs(word["bottom"] - bottom) <= tolerance or
                      overlap / minimum_height >= 0.5):
            lines[-1].append(word)
        else:
            lines.append([word])
    for line in lines:
        line.sort(key=lambda w: (w["x0"], w["id"]))
    return lines


def text_of(words: Iterable[Word]) -> str:
    return " ".join(w["text"] for w in words)


def read_words(page: Any) -> tuple[list[Word], dict[int, Style]]:
    """Keep ligatures and duplicate glyphs; audit instead of deduplicating.

    When the page stores its own space characters, they decide where words end, in
    the order they were written: justified cells stretch letters ("s t a n d a r t")
    and overlap digits with the space before them. Otherwise only gaps can decide.
    """
    spaces = sum(str(c["text"]).isspace() for c in page.chars)
    explicit = spaces >= len(page.chars) * 0.05
    extracted = page.extract_words(x_tolerance=2, x_tolerance_ratio=0.35 if explicit else None,
                                   use_text_flow=explicit, y_tolerance=3, keep_blank_chars=False,
                                   expand_ligatures=False, return_chars=True)
    words: list[Word] = []
    styles: dict[int, Style] = {}
    for i, w in enumerate(extracted):
        words.append(Word(id=i, text=w["text"], x0=float(w["x0"]), x1=float(w["x1"]),
                          top=float(w["top"]), bottom=float(w["bottom"])))
        chars = w["chars"]
        bold = sum(bool(BOLD_FONT.search(str(c.get("fontname", "")))) for c in chars)
        italic = sum(bool(ITALIC_FONT.search(str(c.get("fontname", "")))) for c in chars)
        styles[i] = Style(size=round(statistics.median(float(c["size"]) for c in chars), 1),
                          bold=bold * 2 > len(chars), italic=italic * 2 > len(chars))
    return words, styles


def get_words(page: Any) -> list[Word]:
    return read_words(page)[0]


def margin_key(line: list[Word], height: float, config: Config) -> str | None:
    """Learn repeated lines only in narrow page-margin bands."""
    bbox = bounds(line)
    band = "top" if bbox[3] < height * config.margin_fraction else (
        "bottom" if bbox[1] > height * (1 - config.margin_fraction) else "")
    return band + ":" + canonical(text_of(line)) if band else None


def is_top_page_number(line: list[Word], height: float, width: float, config: Config) -> bool:
    """Shape and position only; callers also require repetition across pages."""
    x0, _, x1, bottom = bounds(line)
    return (bottom < height * config.margin_fraction and width * 0.35 < (x0+x1)/2 < width * 0.65
            and PAGE_NUMBER.fullmatch(text_of(line)) is not None)


def left_margin(lines: list[list[Word]]) -> float | None:
    """Leftmost position shared by at least two lines."""
    counts = Counter(round(bounds(line)[0]) for line in lines)
    shared = [x for x, count in counts.items() if count >= 2]
    return float(min(shared)) if shared else None


def is_indented(line: list[Word], left: float) -> bool:
    x0, top, _, bottom = bounds(line)
    return x0 - left > (bottom - top) * 0.8


def discover_layout(pdf: Any, config: Config) -> Layout:
    """First pass: repeated-margin signatures, body size, and paragraph indentation."""
    counts: Counter[str] = Counter()
    sizes: Counter[float] = Counter()
    indented = markers = 0
    for page in pdf.pages:
        words, styles = read_words(page)
        lines = lines_of(words, config.line_tolerance)
        keys = {key for line in lines if (key := margin_key(line, page.height, config))}
        if lines and is_top_page_number(lines[0], page.height, page.width, config):
            keys.add(TOP_PAGE_NUMBER)
        counts.update(keys)
        sizes.update(style["size"] for style in styles.values())
        left = left_margin(lines)
        for line in lines:
            # Articles and numbered paragraphs show whether paragraphs open with an indent.
            if left is not None and (heading_level(text_of(line), {}) or 0) in (2, 3):
                markers += 1
                indented += is_indented(line, left)
        page.close()
    threshold = max(3, math.ceil(len(pdf.pages) * config.repetition_fraction))
    return Layout(noise={key for key, count in counts.items() if count >= threshold},
                  body_size=sizes.most_common(1)[0][0] if sizes else 0.0,
                  first_line_indent=markers >= 5 and indented >= markers * 0.8)


def separate_noise(words: list[Word], height: float, repeated: set[str],
                   config: Config, width: float | None = None) -> tuple[list[Word], list[dict[str, Any]]]:
    """Exclude margin noise from Markdown but retain every excluded token."""
    kept: list[Word] = []
    removed: list[dict[str, Any]] = []
    physical_lines = lines_of(words, config.line_tolerance)
    for line in physical_lines:
        key = margin_key(line, height, config)
        page_number = (bounds(line)[1] > height * (1 - config.margin_fraction) and
                       line is physical_lines[-1] and
                       (width is None or width * 0.35 < (bounds(line)[0]+bounds(line)[2])/2 < width * 0.65) and
                       re.fullmatch(r"\d{1,5}", text_of(line)) is not None)
        top_number = (TOP_PAGE_NUMBER in repeated and width is not None and
                      line is physical_lines[0] and is_top_page_number(line, height, width, config))
        if key in repeated or page_number or top_number:
            removed.append({"reason": "bottom_page_number" if page_number else
                            "top_page_number" if top_number else "repeated_margin", "words": line})
        else:
            kept.extend(line)
    return kept, removed


def separate_footnotes(words: list[Word], styles: dict[int, Style], rules: list[float], layout: Layout,
                       config: Config) -> tuple[list[Word], list[Block], list[Word]]:
    """Split page-end notes from the body; returns body, note blocks, separator words.

    A separator (drawn rule or a line of dashes) is always required, and the lines
    below it must open with a note number. They are notes if all of them are in
    smaller-than-body type, or, after typed dashes only, while they stay italic:
    regulations print notes in body size, followed by a table or an annex.
    """
    lines = lines_of(words, config.line_tolerance)
    for index, line in enumerate(lines):
        typed_rule = re.fullmatch(r"[-–—_\s]{5,}", text_of(line)) is not None
        previous_bottom = bounds(lines[index-1])[3] if index else 0.0
        drawn_rule = any(previous_bottom - 2 <= y <= bounds(line)[1] + 2 for y in rules)
        notes = lines[index+1:] if typed_rule else lines[index:]
        if not (typed_rule or drawn_rule) or not notes:
            continue
        after: list[list[Word]] = []
        if any(statistics.median(styles[w["id"]]["size"] for w in note) > layout.body_size - 0.5
               for note in notes):
            italic = 0
            while typed_rule and italic < len(notes) and all(
                    styles[w["id"]]["italic"] for w in notes[italic]):
                italic += 1
            notes, after = notes[:italic], notes[italic:]
        blocks: list[Block] = []
        number = 0
        for note in notes:
            marker = re.match(r"\(?(\d{1,3})\)?\s+\S", text_of(note))
            # Notes count upwards, so a wrapped "(1) numaralı ..." line stays in its note.
            if marker and (not blocks or int(marker.group(1)) == number + 1):
                number = int(marker.group(1))
                blocks.append(Block("footnote", list(note), "", bounds(note), metadata={"number": number}))
            elif blocks:
                blocks[-1].words.extend(note)
            else:
                break
        if blocks:
            for block in blocks:
                block.bbox = bounds(block.words)
            body = [w for body_line in lines[:index] + after for w in body_line]
            return body, blocks, list(line) if typed_rule else []
    return words, [], []


def at_page_edge(bbox: BBox, height: float) -> bool:
    """Frames of tables cut by a page break are drawn into the unprinted margin."""
    return bbox[1] < height * 0.045 or bbox[3] > height * 0.95


def is_header_row(rows: list[list[list[Word]]], styles: dict[int, Style]) -> bool:
    """Every column opens in bold in the first row, and no longer does in the second."""
    def opens_bold(cells: list[list[Word]]) -> bool:
        return all(cell and styles[cell[0]["id"]]["bold"] for cell in cells)
    return (bool(styles) and len(rows[0]) >= 2 and opens_bold(rows[0])
            and (len(rows) == 1 or not opens_bold(rows[1])))


def extract_tables(page: Any, words: list[Word], config: Config, issues: list[str],
                   styles: dict[int, Style] | None = None) -> tuple[list[Block], list[Word]]:
    """Assign tokens to geometric cells exactly once; fall back on ambiguity.

    Generic headers prevent promoting the first data row into a false header; a
    source row becomes the header only on typographic evidence (is_header_row).
    Merged-cell topology is retained in metadata and requires visual review.
    """
    blocks: list[Block] = []
    consumed: set[int] = set()
    # Filled text/background rectangles are not borders. Thin filled rectangles
    # ARE borders in PDFs exported by Word; lines_strict would miss them entirely.
    geometry = page.filter(lambda obj: obj.get("object_type") != "rect" or
                           min(obj["width"], obj["height"]) <= 2 or obj.get("stroke"))
    tables = sorted(geometry.find_tables(config.table_settings),
                    key=lambda t: (-(t.bbox[2]-t.bbox[0])*(t.bbox[3]-t.bbox[1])))
    for table in tables:
        if len(table.columns) < 2:
            continue
        # A lone row is a table only where a page break cut it off.
        if len(table.rows) < 2 and not at_page_edge(table.bbox, page.height):
            continue
        local = [w for w in words if inside(w, table.bbox)]
        if not local:
            continue
        if any(w["id"] in consumed for w in local):
            issues.append("overlapping_table_candidate")
            continue
        cells = [(r, c, cell) for r, row in enumerate(table.rows)
                 for c, cell in enumerate(row.cells) if cell is not None]
        assigned: dict[tuple[int, int], list[Word]] = {(r, c): [] for r, c, _ in cells}
        valid = True
        for word in local:
            owners = [(r, c, cell) for r, c, cell in cells if inside(word, cell)]
            if len(owners) != 1:
                valid = False
                break
            r, c, cell = owners[0]
            assigned[r, c].append(word)
            if word["x0"] < cell[0]-2 or word["x1"] > cell[2]+2:
                issues.append("word_crosses_cell_boundary")
        if not valid:
            issues.append("ambiguous_table_ownership_fallback_to_text")
            continue
        ordered: list[Word] = []
        grid: list[list[str]] = []
        topology: list[dict[str, Any]] = []
        cell_rows: list[list[list[Word]]] = []
        spans = [(row.bbox[1], row.bbox[3]) if hasattr(row, "bbox") else (0.0, 0.0) for row in table.rows]
        filled = [r for r in range(len(table.rows)) if any(assigned.get((r, c)) for c in range(len(table.rows[r].cells)))]
        ncols = max(len(row.cells) for row in table.rows)
        for r, row in enumerate(table.rows):
            # A row moved whole to the next page leaves its empty frame behind.
            if not filled[0] <= r <= filled[-1]:
                continue
            output_row: list[str] = []
            cell_rows.append([])
            for c in range(ncols):
                cell_words = [w for line in lines_of(assigned.get((r, c), []),
                                                    config.line_tolerance) for w in line]
                ordered.extend(cell_words)
                cell_rows[-1].append(cell_words)
                output_row.append(escape_text(text_of(cell_words)))
                cell = row.cells[c] if c < len(row.cells) else None
                topology.append({"row": r - filled[0], "column": c, "bbox": cell,
                                 "word_ids": [w["id"] for w in cell_words]})
                if cell is None:
                    issues.append("merged_or_missing_table_cell")
            grid.append(output_row)
        has_header = is_header_row(cell_rows, styles or {})
        header = grid[0] if has_header else [f"Column {c+1}" for c in range(ncols)]
        markdown = "\n".join("| " + " | ".join(row) + " |" for row in
                             [header, ["---"] * ncols, *grid[1 if has_header else 0:]])
        metadata: dict[str, Any] = {
            "cells": topology, "generated_header": not has_header, "rows": len(grid), "columns": ncols,
            "frame": {"x": sorted({round(cell[0]) for _, _, cell in cells} | {round(table.bbox[2])}),
                      "first_row": spans[0], "last_row": spans[-1], "last_row_empty": filled[-1] < len(spans)-1}}
        if has_header:
            metadata["header"] = [text_of(cell) for cell in cell_rows[0]]
        notes = [r for r, row in enumerate(cell_rows)
                 if sum(cell is not None for cell in table.rows[r + filled[0]].cells) == 1
                 and re.match(r"\(\d+\)", text_of(row[0]))]
        if notes:
            metadata["note_rows"] = notes
        blocks.append(Block("table", ordered, markdown, tuple(table.bbox), metadata=metadata))
        consumed.update(w["id"] for w in local)
        issues.append("table_layout_requires_review")
    return blocks, [w for w in words if w["id"] not in consumed]


def link_table(table: Block, previous: Block | None, height: float, issues: list[str]) -> None:
    """Join the first table of a page to the one that ended the page before it.

    Pages stay separate in Markdown and evidence. The link, caption and column names
    are metadata, so that a consumer never sees a row without its headings.
    """
    if previous is None or previous.kind != "table":
        return
    old, new = previous.metadata["frame"], table.metadata["frame"]
    if len(old["x"]) != len(new["x"]) or any(abs(a-b) > 3 for a, b in zip(old["x"], new["x"])):
        return
    table.metadata["continues_previous_page"] = True
    # A cut row is framed on both pages, at the same height and past the printed area.
    same_height = abs((old["last_row"][1]-old["last_row"][0]) - (new["first_row"][1]-new["first_row"][0])) <= 1.5
    cut = not old["last_row_empty"] and same_height and new["first_row"][0] < height * 0.045
    if cut:
        table.metadata["first_row_continues"] = True
        issues.append("table_row_continues_from_previous_page")
    if "caption" in previous.metadata:
        table.metadata["caption"] = previous.metadata["caption"]
    if "header" in previous.metadata and "header" not in table.metadata:
        table.metadata["header"] = list(previous.metadata["header"])
        if cut and previous.metadata["rows"] == 1:
            # The header itself was cut: complete the column names.
            table.metadata["first_row_completes_header"] = True
            rest = table.markdown.splitlines()[2]
            cells = [unescape_text(c.strip()) for c in re.split(r"(?<!\\)\|", rest)[1:-1]]
            table.metadata["header"] = [canonical(f"{a} {b}") for a, b in zip(table.metadata["header"], cells)]


def text_blocks(words: list[Word], config: Config, issues: list[str],
                left: float | None = None) -> list[Block]:
    """Join soft line wraps; preserve gaps, clauses, and suspicious flow.

    No dehyphenation: a line-final hyphen may be lexical or discretionary.
    `left` is given only when the document indents the first line of paragraphs:
    an indented line then opens a block, and a marker at the margin is wrapped
    running text ("... (b), (c) ve / (d) bentlerinde"), not structure.
    """
    result: list[Block] = []
    current: list[Word] = []
    previous: list[Word] | None = None
    previous_special = False
    for line in lines_of(words, config.line_tolerance):
        value = text_of(line)
        gap = bounds(line)[1] - bounds(previous)[3] if previous else 0
        size = statistics.median(w["bottom"]-w["top"] for w in line)
        large_horizontal_gap = any(b["x0"]-a["x1"] > max(28, size * 3)
                                   for a, b in zip(line, line[1:]))
        if large_horizontal_gap:
            issues.append("possible_columns_or_unruled_table")
        level = heading_level(value, {})
        item = DECIMAL_ITEM.match(value)
        special = level is not None or item is not None
        indented = left is not None and is_indented(line, left)
        # Centered lines of one title share a block; an indented paragraph never joins them.
        centered = indented and bounds(line)[0] - left > size * 4
        opens = indented and not (centered and previous is not None and
                                  bounds(previous)[0] - left > size * 4)
        wrapped_marker = (left is not None and not indented and
                          (item is not None or (level is not None and level >= 3)))
        if wrapped_marker:
            issues.append("marker_at_margin_kept_as_running_text")
            special = False
        if current and (gap > size * 0.65 or special or opens or previous_special or large_horizontal_gap):
            result.append(Block("text", current, "", bounds(current), metadata=metadata))
            current = []
        if not current:
            metadata = {"running_text": True} if wrapped_marker else {}
        if previous and text_of(previous).endswith("-"):
            issues.append("line_final_hyphen_preserved")
        current.extend(line)
        previous = line
        # An indented (or dotted) decimal item wraps like any paragraph.
        wraps = item is not None and (left is not None or item.group(0).rstrip().endswith("."))
        previous_special = special and not wraps and split_marker(value) is None
    if current:
        result.append(Block("text", current, "", bounds(current), metadata=metadata))
    return result


def is_name(block: Block) -> bool:
    return block.kind == "text" and is_name_text(text_of(block.words))


def is_title(block: Block, styles: dict[int, Style]) -> bool:
    """A name printed entirely in bold."""
    return is_name(block) and all(styles[w["id"]]["bold"] for w in block.words
                                  if re.search(r"[^\W\d_]", w["text"]))


def label_titles(blocks: list[Block], styles: dict[int, Style], issues: list[str],
                 previous: Block | None = None) -> None:
    """Attach titles forward: they precede the article (or follow the section) they name.

    `previous` is the last body block of the preceding page.
    """
    if previous and previous.metadata.get("title_at_page_end") and blocks:
        if TR_ARTICLE.match(text_of(blocks[0].words)):
            blocks[0].metadata["title"] = title_label(text_of(previous.words))
    for index, block in enumerate(blocks):
        before = blocks[index-1] if index else previous
        if block.kind == "table" and before and before.kind == "table_title":
            block.metadata["caption"] = text_of(before.words)
        section = text_of(before.words) if before else ""
        # The line after BÖLÜM or EK is its name even when it is not printed in bold.
        if names_section(section) and is_name(block) and not TR_TABLE.fullmatch(text_of(block.words)):
            block.kind = "section_title"
            block.metadata["section"] = section
            if index and before:
                before.metadata["title"] = title_label(text_of(block.words))
            continue
        following = blocks[index+1] if index + 1 < len(blocks) else None
        if is_name(block) and (TR_TABLE.fullmatch(text_of(block.words)) or (
                following and following.kind == "table" and is_title(block, styles))):
            block.kind = "table_title"
            continue
        if not is_title(block, styles):
            continue
        article = TR_ARTICLE.match(text_of(following.words)) if following else None
        if article and following:
            block.kind = "article_title"
            block.metadata["article"] = article.group(1)
            following.metadata["title"] = title_label(text_of(block.words))
        elif following is None or following.kind == "footnote":
            block.metadata["title_at_page_end"] = True
            issues.append("title_at_page_end_requires_review")


def assemble_blocks(blocks: list[Block], context: dict[str, str], issues: list[str]) -> None:
    """Attach persistent legal context and emit Markdown in geometric order."""
    for block in blocks:
        if block.kind == "text":
            value = text_of(block.words)
            marker = None if block.metadata.get("running_text") else open_marker(value, context)
            if marker:
                issues.extend(marker.issues)
                block.kind = "heading"
                block.metadata["level"] = marker.level
                # A joined marker stays inline: adding its missing space would change the source.
                block.markdown = escape_text(value) if marker.joined else (
                    "#" * marker.level + " " + escape_text(marker.title))
                if marker.body is not None:
                    block.markdown += "\n\n" + escape_text(marker.body)
            else:
                block.markdown = escape_text(value)
        elif block.kind in ("article_title", "section_title", "table_title"):
            block.markdown = escape_text(text_of(block.words))
        elif block.kind == "footnote":
            # A note belongs to its reference, not to the article that ends the page.
            block.markdown = "> " + escape_text(text_of(block.words))
            block.context = {}
            continue
        block.context = context.copy()
        if block.kind == "article_title":
            block.context = {k: v for k, v in context.items() if k == "1"} | {"2": block.metadata["article"]}
        if block.kind == "heading":
            close_article(text_of(block.words), context)


def emitted_text(block: dict[str, Any]) -> str:
    """Recover ONLY source content from our strictly controlled Markdown."""
    md = block["markdown"]
    if block["kind"] == "table":
        values: list[str] = []
        rows = md.splitlines()
        for row in rows[2:] if block["metadata"]["generated_header"] else rows[:1] + rows[2:]:
            # Our escaping always escapes source pipes; unescaped pipes delimit cells.
            cells = re.split(r"(?<!\\)\|", row)[1:-1]
            values.extend(unescape_text(c.strip()) for c in cells)
        return canonical(" ".join(values))
    if block["kind"] == "heading":
        md = re.sub(r"^#{1,6} ", "", md)
    if block["kind"] == "footnote":
        md = md.removeprefix("> ")
    return canonical(unescape_text(md))


def validate_record(record: dict[str, Any]) -> list[str]:
    """Check token coverage, uniqueness, identity, and serialization order."""
    failures: list[str] = []
    source = {w["id"]: w for w in record["words"]}
    accounted = [w for b in record["blocks"] for w in b["words"]]
    accounted += [w for item in record["excluded"] for w in item["words"]]
    if Counter(w["id"] for w in accounted) != Counter(source.keys()):
        failures.append("source_word_coverage_or_duplication_failure")
    if any(source.get(w["id"]) != w for w in accounted):
        failures.append("source_word_identity_failure")
    for block in record["blocks"]:
        if emitted_text(block) != canonical(text_of(block["words"])):
            failures.append("markdown_serialization_content_or_order_failure")
    return sorted(set(failures))


def convert(source: Path, output: Path, config: Config) -> int:
    """Run two extraction passes, streaming evidence and Markdown per page.

    An existing output directory is never overwritten. A failed run leaves
    RUNNING.json and partial evidence for diagnosis; no release file is created.
    """
    source = source.resolve(strict=True)
    output.mkdir(parents=True, exist_ok=False)
    (output / "RUNNING.json").write_text(json.dumps({"source": str(source)}), encoding="utf-8")
    shutil.copyfile(source, output / "source.pdf")
    source_hash = sha256(output / "source.pdf")
    page_reports: list[dict[str, Any]] = []
    context: dict[str, str] = {}
    previous_block: Block | None = None
    (output / "review").mkdir()
    # PdfReader caches document objects; content evidence itself is streamed.
    with (output / "source.pdf").open("rb") as independent_stream, \
            pdfplumber.open(output / "source.pdf") as pdf, \
            (output / "candidate.md").open("wb") as markdown, \
            gzip.open(output / "evidence.jsonl.gz", "wt", encoding="utf-8") as evidence:
        independent = PdfReader(independent_stream, strict=False)
        if independent.is_encrypted:
            raise ValueError("Encrypted PDF: provide a locally decrypted copy.")
        LOG.info("Learning margin patterns across %d pages", len(pdf.pages))
        layout = discover_layout(pdf, config)
        for number, page in enumerate(pdf.pages, 1):
            issues: list[str] = []
            words, styles = read_words(page)
            chars = [{key: char.get(key) for key in
                      ("text", "x0", "x1", "top", "bottom", "fontname", "size", "upright")}
                     for char in page.chars]
            raw = "".join(str(c["text"] or "") for c in chars)
            if not words:
                issues.append("no_text_layer_requires_local_ocr")
            if "\ufffd" in raw or re.search(r"\(cid:\d+\)", raw):
                issues.append("unmapped_or_replacement_glyph")
            if any(unicodedata.category(c) in {"Co", "Cs"} or
                   (unicodedata.category(c) == "Cc" and not c.isspace()) for c in raw):
                issues.append("private_use_or_control_glyph_requires_review")
            if any(not c["upright"] for c in chars):
                issues.append("rotated_text_requires_review")
            if character_counts(raw) != character_counts(text_of(words)):
                issues.append("glyph_to_word_accounting_mismatch")
            try:
                other = independent.pages[number-1].extract_text() or ""
                delta_a = character_counts(raw) - character_counts(other)
                delta_b = character_counts(other) - character_counts(raw)
                if delta_a or delta_b:
                    issues.append("independent_parser_character_mismatch")
                independent_check = {"pdfplumber_only": dict(delta_a), "pypdf_only": dict(delta_b)}
            except Exception as error:
                other = ""
                independent_check = {"error": str(error)}
                issues.append("independent_parser_failed")
            # Body images/vectors may carry relationships absent from the text layer.
            body_images = [obj for obj in page.images if
                           page.height * config.margin_fraction <
                           (obj.get("top", 0) + obj.get("bottom", 0)) / 2 <
                           page.height * (1-config.margin_fraction)]
            if body_images or page.curves:
                issues.append("graphics_or_diagram_semantics_require_review")
            kept, excluded = separate_noise(words, page.height, layout.noise, config, page.width)
            try:
                tables, remaining = extract_tables(page, kept, config, issues, styles)
            except Exception as error:
                LOG.warning("Table extraction failed on page %d: %s", number, error)
                issues.append("table_extraction_failed_fallback_to_text")
                tables, remaining = [], kept
            rules = [r["top"] for r in page.lines + page.rects
                     if r["bottom"] - r["top"] < 2 and r["x1"] - r["x0"] > 40]
            remaining, footnotes, separator = separate_footnotes(remaining, styles, rules, layout, config)
            if separator:
                excluded.append({"reason": "footnote_separator", "words": separator})
            left = left_margin(lines_of(remaining, config.line_tolerance)) if layout.first_line_indent else None
            # Partition text at table boundaries so paragraphs cannot jump over a table.
            blocks: list[Block] = list(tables)
            cuts = sorted({b.bbox[1] for b in tables} | {b.bbox[3] for b in tables})
            partitions: dict[int, list[Word]] = {}
            for word in remaining:
                region = sum(word["top"] >= cut for cut in cuts)
                partitions.setdefault(region, []).append(word)
            for group in partitions.values():
                blocks.extend(text_blocks(group, config, issues, left))
            blocks.extend(footnotes)
            blocks.sort(key=lambda b: (b.bbox[1], b.bbox[0]))
            if blocks and blocks[0].kind == "table":
                link_table(blocks[0], previous_block, page.height, issues)
            label_titles(blocks, styles, issues, previous_block)
            assemble_blocks(blocks, context, issues)
            previous_block = next((b for b in reversed(blocks) if b.kind != "footnote"), previous_block)
            if number > 1 and blocks and blocks[0].kind == "text":
                issues.append("page_boundary_continuation_requires_review")
            for block in blocks:
                block.start = markdown.tell()
                markdown.write((block.markdown + "\n\n").encode("utf-8"))
                block.end = markdown.tell()
            record = {"page": number, "width": page.width, "height": page.height,
                      "chars": chars, "words": words, "excluded": excluded,
                      "blocks": [asdict(b) for b in blocks], "independent_text": other,
                      "independent_check": independent_check}
            failures = validate_record(record)
            record["failures"] = failures
            record["issues"] = sorted(set(issues))
            # All source pages, including apparently clean ones, get a visual reference.
            try:
                page.to_image(resolution=config.render_dpi).save(output / "review" / f"page-{number:04}.png")
            except Exception as error:
                record["issues"].append("page_render_failed")
                record["render_error"] = str(error)
            dump_line(evidence, record)
            page_reports.append({"page": number, "words": len(words),
                                 "excluded_words": sum(len(e["words"]) for e in excluded),
                                 "tables": len(tables), "issues": record["issues"], "failures": failures})
            page.close()
            if number % 10 == 0:
                LOG.info("Processed %d/%d pages", number, len(pdf.pages))
    report = {"schema_version": 1, "status": "blocked" if any(p["failures"] for p in page_reports)
              else "review_required", "source_sha256": source_hash,
              "candidate_sha256": sha256(output / "candidate.md"),
              "evidence_sha256": sha256(output / "evidence.jsonl.gz"),
              "config": asdict(config), "versions": {"python": sys.version,
              "pdfplumber": pdfplumber.__version__, "pypdf": __import__("pypdf").__version__},
              "pages": page_reports, "issue_counts": dict(Counter(i for p in page_reports for i in p["issues"])),
              "note": "Coverage proves emitted text accounting, not visual reading order or semantic fidelity."}
    (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    review = {"source_sha256": source_hash, "candidate_sha256": report["candidate_sha256"],
              "reviewer": "", "pages": [{"page": p["page"], "approved": False, "note": ""} for p in page_reports]}
    (output / "review-template.json").write_text(json.dumps(review, indent=2), encoding="utf-8")
    (output / "RUNNING.json").unlink()
    LOG.info("Finished: %s; %s", report["status"], output)
    return 2 if report["status"] == "blocked" else 3


def verify(output: Path) -> dict[str, Any]:
    """Recheck final files, hashes, offsets and per-block source token order."""
    if (output / "RUNNING.json").exists():
        raise ValueError("Incomplete conversion (RUNNING.json exists).")
    report = json.loads((output / "report.json").read_text(encoding="utf-8"))
    for name, key in (("source.pdf", "source_sha256"), ("candidate.md", "candidate_sha256"),
                      ("evidence.jsonl.gz", "evidence_sha256")):
        if sha256(output / name) != report[key]:
            raise ValueError(f"Artifact changed: {name}")
    pages = 0
    end = 0
    with gzip.open(output / "evidence.jsonl.gz", "rt", encoding="utf-8") as evidence, \
            (output / "candidate.md").open("rb") as md:
        for line in evidence:
            record = json.loads(line)
            pages += 1
            if record["page"] != pages or validate_record(record):
                raise ValueError(f"Evidence validation failed on page {pages}")
            for block in record["blocks"]:
                if block["start"] != end:
                    raise ValueError("Non-contiguous Markdown offsets")
                expected = (block["markdown"] + "\n\n").encode("utf-8")
                if block["end"] - block["start"] != len(expected) or md.read(len(expected)) != expected:
                    raise ValueError(f"Markdown differs from source accounting on page {pages}")
                end = block["end"]
        if md.read(1) or pages != len(report["pages"]):
            raise ValueError("Unexpected trailing content or page count")
    return report


def release(output: Path, review_path: Path) -> int:
    """Publish ready.md only with a complete, hash-bound local human review."""
    report = verify(output)
    if report["status"] == "blocked":
        raise ValueError("Accounting failures cannot be overridden by review.")
    review = json.loads(review_path.read_text(encoding="utf-8"))
    if any(review.get(key) != report[key] for key in ("source_sha256", "candidate_sha256")):
        raise ValueError("Review refers to different source/output hashes.")
    if not isinstance(review.get("reviewer"), str) or not review["reviewer"].strip():
        raise ValueError("A named reviewer is required.")
    decisions = review.get("pages", [])
    if [p.get("page") for p in decisions] != [p["page"] for p in report["pages"]]:
        raise ValueError("Every page must be reviewed exactly once, in order.")
    if any(p.get("approved") is not True or not isinstance(p.get("note"), str)
           or not p["note"].strip() for p in decisions):
        raise ValueError("Every page needs explicit approval and a review note.")
    target = output / "ready.md"
    if target.exists():
        raise FileExistsError(target)
    with (output / "accepted-review.json").open("x", encoding="utf-8") as accepted:
        json.dump(review, accepted, ensure_ascii=False, indent=2)
    pending = output / "ready.md.pending"
    with pending.open("xb") as dest, (output / "candidate.md").open("rb") as src:
        shutil.copyfileobj(src, dest)
    pending.rename(target)
    LOG.info("Human-reviewed output released: %s", target)
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI exit codes: 0 verified/released, 1 error, 2 blocked, 3 needs review."""
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    convert_parser = sub.add_parser("convert", help="Create a new evidence-backed candidate")
    convert_parser.add_argument("source", type=Path)
    convert_parser.add_argument("output", type=Path)
    convert_parser.add_argument("--table-settings", type=Path, help="Local pdfplumber table settings JSON")
    convert_parser.add_argument("--dpi", type=int, default=110)
    convert_parser.add_argument("--margin-fraction", type=float, default=0.16)
    verify_parser = sub.add_parser("verify", help="Verify evidence, not semantic correctness")
    verify_parser.add_argument("output", type=Path)
    release_parser = sub.add_parser("release", help="Accept a completed local visual review")
    release_parser.add_argument("output", type=Path)
    release_parser.add_argument("--review", type=Path, required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        if args.command == "convert":
            if not 72 <= args.dpi <= 300:
                raise ValueError("DPI must be between 72 and 300.")
            if not 0.03 <= args.margin_fraction <= 0.20:
                raise ValueError("Margin fraction must be between 0.03 and 0.20.")
            settings = json.loads(args.table_settings.read_text(encoding="utf-8")) if args.table_settings else {}
            if not isinstance(settings, dict):
                raise ValueError("Table settings must be a JSON object.")
            return convert(args.source, args.output, Config(render_dpi=args.dpi, table_settings=settings,
                                                            margin_fraction=args.margin_fraction))
        if args.command == "verify":
            report = verify(args.output)
            LOG.info("Accounting and hashes verified; semantic status: %s", report["status"])
            return 0
        return release(args.output, args.review)
    except (Exception, KeyboardInterrupt) as error:
        LOG.error("%s: %s", type(error).__name__, error)
        return 1


if __name__ == "__main__":
    sys.exit(main())