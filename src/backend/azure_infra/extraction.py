"""Pulls text out of documents for Azure mode.

AZURE_EXTRACTOR picks how:
* local (default): the same PyMuPDF / python-docx extractor as PLATFORM=local.
  It costs nothing per page, but finds no images to describe, and scanned pages
  are only OCR'd if Tesseract is installed.
* document_intelligence: the Layout model, described below. It's billed per page.

For Document Intelligence, we turn the Layout model's output into the same "[PAGE n]" text the local
extractor produces. That way the existing section and chunk code
(indexing/chunking.py) works as-is, and section numbers and page citations
behave exactly the same.

A few things happen along the way:
* Page headers, footers and page numbers are thrown away.
* Tables are written out as "| cell | cell |", one line per row.
* Each image turns into a "[FIGURE <id>]" line where it sits in the text. Later
  the indexer replaces that with an AI-written description of the image (see
  describe_image in models.py).
"""
import base64
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from indexing.chunking import _match_heading
from indexing.extraction import extension_for, extract_text

LOGGER = logging.getLogger("document-qna.azure.extraction")

LAYOUT_MODEL = "prebuilt-layout"
TEXT_EXTENSIONS = {".txt", ".md"}
LAYOUT_EXTENSIONS = {".pdf", ".docx"}
ALLOWED_EXTENSIONS = TEXT_EXTENSIONS | LAYOUT_EXTENSIONS

SKIPPED_ROLES = {"pageHeader", "pageFooter", "pageNumber"}
HEADING_ROLES = {"title", "sectionHeading"}
FIGURE_LINE = re.compile(r"^\[FIGURE ([^\]]+)\]$")
SELECTION_MARKS = re.compile(r":(?:un)?selected:")
MAX_FIGURES_PER_DOCUMENT = 60


@dataclass
class Figure:
    # One image found by Document Intelligence. image, description and blob_name
    # are filled in later by the indexer.
    id: str
    page: int
    caption: str = ""
    image: Optional[bytes] = None
    description: str = ""
    blob_name: str = ""


@dataclass
class ExtractedDocument:
    content: str
    figures: dict = field(default_factory=dict)


def figure_marker(figure_id: str) -> str:
    return f"[FIGURE {figure_id}]"


def _get(obj: Any, name: str, default: Any = None) -> Any:
    """Reads a field from either an SDK model or a plain dict (the tests use dicts)."""
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _page(item: Any) -> int:
    regions = _get(item, "bounding_regions") or []
    return int(_get(regions[0], "page_number", 1)) if regions else 1


def _first_offset(item: Any) -> int:
    spans = _get(item, "spans") or []
    return int(_get(spans[0], "offset", 0)) if spans else 0


# Document Intelligence lists a table's text twice: once as normal paragraphs and once
# as table cells. These two helpers find the character ranges covered by tables and
# figures, so layout_to_text can skip those paragraphs and write each table only once.
def _ranges(items: Iterable[Any]) -> list:
    ranges = []
    for item in items:
        for span in _get(item, "spans") or []:
            start = int(_get(span, "offset", 0))
            ranges.append((start, start + int(_get(span, "length", 0))))
    return ranges


def _inside(offset: int, ranges: list) -> bool:
    return any(start <= offset < end for start, end in ranges)


def _clean(text: str) -> str:
    return " ".join(SELECTION_MARKS.sub("", text or "").split())


def _table_lines(table: Any) -> list:
    rows: dict = {}
    for cell in _get(table, "cells") or []:
        rows.setdefault(int(_get(cell, "row_index", 0)), []).append(
            (int(_get(cell, "column_index", 0)), _clean(_get(cell, "content", "")))
        )
    return [
        "| " + " | ".join(text for _, text in sorted(cells)) + " |"
        for _, cells in sorted(rows.items())
    ]


def _heading_line(text: str) -> str:
    # Leave "5. Parental leave" alone so the chunker can read the number. Any other
    # heading Document Intelligence spotted gets turned into a Markdown heading.
    return text if _match_heading(text) else f"## {text}"


def layout_to_text(result: Any) -> ExtractedDocument:
    """Turns a Layout AnalyzeResult into "[PAGE n]" text, plus details about the figures."""
    tables = _get(result, "tables") or []
    figures = (_get(result, "figures") or [])[:MAX_FIGURES_PER_DOCUMENT]
    table_ranges = _ranges(tables)
    figure_ranges = _ranges(figures)

    # (offset, page, lines), in the order you'd read them.
    items: list = []
    for paragraph in _get(result, "paragraphs") or []:
        role = _get(paragraph, "role")
        offset = _first_offset(paragraph)
        if role in SKIPPED_ROLES or _inside(offset, table_ranges) or _inside(offset, figure_ranges):
            continue
        text = _clean(_get(paragraph, "content", ""))
        if not text:
            continue
        line = _heading_line(text) if role in HEADING_ROLES else text
        items.append((offset, _page(paragraph), [line]))

    for table in tables:
        lines = _table_lines(table)
        caption = _clean(_get(_get(table, "caption") or {}, "content", ""))
        if caption:
            # The colon on the end stops the chunker from mistaking the caption for a
            # new section heading, which would separate the table from its section.
            lines.insert(0, caption if caption[-1] in ".:;" else f"{caption}:")
        if lines:
            items.append((_first_offset(table), _page(table), lines))

    extracted_figures: dict = {}
    for figure in figures:
        figure_id = str(_get(figure, "id", "")) or f"figure-{len(extracted_figures) + 1}"
        caption = _clean(_get(_get(figure, "caption") or {}, "content", ""))
        extracted_figures[figure_id] = Figure(id=figure_id, page=_page(figure), caption=caption)
        items.append((_first_offset(figure), _page(figure), [figure_marker(figure_id)]))

    items.sort(key=lambda item: item[0])
    parts: list = []
    current_page = None
    for _, page, lines in items:
        if page != current_page:
            parts.append(f"\n[PAGE {page}]")
            current_page = page
        parts.extend(lines)
    return ExtractedDocument(content="\n".join(parts).strip(), figures=extracted_figures)


def extract_document(document_intelligence: Any, filename: str, file_bytes: bytes,
                     with_images: bool = True) -> ExtractedDocument:
    """Uses Document Intelligence if a client is given, otherwise the local extractor."""
    extension = extension_for(filename)
    if extension in TEXT_EXTENSIONS:
        return ExtractedDocument(content=file_bytes.decode("utf-8-sig"))
    if extension not in LAYOUT_EXTENSIONS:
        raise ValueError(f"Unsupported file type: {extension or 'unknown'}")
    if document_intelligence is None:
        return ExtractedDocument(content=extract_text(filename, file_bytes))

    poller = document_intelligence.begin_analyze_document(
        LAYOUT_MODEL,
        {"base64Source": base64.b64encode(file_bytes).decode("ascii")},
        output=["figures"] if with_images else None,
    )
    result = poller.result()
    extracted = layout_to_text(result)
    LOGGER.debug("Layout of %s: %d characters, %d figures",
                 filename, len(extracted.content), len(extracted.figures))

    if with_images and extracted.figures:
        result_id = (getattr(poller, "details", None) or {}).get("operation_id")
        for figure in extracted.figures.values():
            try:
                figure.image = b"".join(document_intelligence.get_analyze_result_figure(
                    model_id=LAYOUT_MODEL, result_id=result_id, figure_id=figure.id,
                ))
            except Exception as error:  # for example, some formats don't support figure crops
                LOGGER.warning("Could not fetch image %s of %s: %s", figure.id, filename, error)
    return extracted
