from io import BytesIO

import fitz
import pytest
from docx import Document

from indexing import extraction
from indexing.extraction import ALLOWED_EXTENSIONS, extension_for, extract_text


@pytest.mark.parametrize("filename, expected", [
    ("Policy.PDF", ".pdf"),
    ("notes.md", ".md"),
    ("archive.tar.gz", ".gz"),
    ("README", ""),
])
def test_extension_for(filename, expected):
    assert extension_for(filename) == expected


def test_allowed_extensions():
    assert ALLOWED_EXTENSIONS == {".pdf", ".docx", ".txt", ".md"}


@pytest.mark.parametrize("filename", ["a.txt", "a.md"])
def test_text_files_strip_bom(filename):
    assert extract_text(filename, "﻿Hello\nWorld".encode("utf-8")) == "Hello\nWorld"


def test_invalid_utf8_raises():
    with pytest.raises(UnicodeDecodeError):
        extract_text("a.txt", b"\xff\xfe\xfa")


def test_docx_skips_empty_paragraphs():
    document = Document()
    for text in ["Leave Policy", "", "  1. Annual leave  ", "Twenty days."]:
        document.add_paragraph(text)
    buffer = BytesIO()
    document.save(buffer)
    assert extract_text("policy.docx", buffer.getvalue()) == "Leave Policy\n1. Annual leave\nTwenty days."


def test_unsupported_extension():
    with pytest.raises(ValueError, match="Unsupported file type: .exe"):
        extract_text("virus.exe", b"x")
    with pytest.raises(ValueError, match="unknown"):
        extract_text("noext", b"x")


def _pdf(*page_texts: str) -> bytes:
    with fitz.open() as pdf:
        for text in page_texts:
            page = pdf.new_page()
            if text:
                page.insert_text((72, 72), text)
        return pdf.tobytes()


def test_pdf_text_with_page_markers(monkeypatch):
    monkeypatch.setattr(extraction.pytesseract, "image_to_string",
                        lambda image: pytest.fail("OCR should not run"))
    page_one = "Annual leave is twenty working days per year for staff."
    page_two = "Sick leave is up to five days per year without certificate."
    text = extract_text("policy.pdf", _pdf(page_one, page_two))
    assert text == f"[PAGE 1]\n{page_one}\n\n[PAGE 2]\n{page_two}"


def test_pdf_falls_back_to_ocr_for_sparse_pages(monkeypatch):
    calls = []

    def fake_ocr(image):
        calls.append(image.size)
        return "  Scanned page text  " if len(calls) == 1 else ""

    monkeypatch.setattr(extraction.pytesseract, "image_to_string", fake_ocr)
    text = extract_text("scan.pdf", _pdf("", "short"))
    assert len(calls) == 2
    # Pages get rendered at 2x zoom for OCR, and if OCR finds nothing the page is dropped.
    assert calls[0][0] > 1000
    assert text == "[PAGE 1]\nScanned page text"


def test_missing_tesseract_keeps_the_text_found(monkeypatch):
    def no_tesseract(image):
        raise extraction.pytesseract.TesseractNotFoundError()

    monkeypatch.setattr(extraction.pytesseract, "image_to_string", no_tesseract)
    assert extract_text("scan.pdf", _pdf("", "short")) == "[PAGE 2]\nshort"
