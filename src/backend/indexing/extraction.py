"""Pulls plain text out of uploaded files (PDF, DOCX, TXT and Markdown).

PDF text gets "[PAGE n]" markers so later steps know which page each line came
from - that's where the page number in a citation comes from.
"""
from io import BytesIO
from pathlib import Path
from typing import Optional

import logging
import fitz
import pytesseract
from docx import Document
from PIL import Image


ALLOWED_EXTENSIONS = {".pdf", ".docx", ".txt", ".md"}
LOGGER = logging.getLogger("document-qna.extraction")


def extension_for(filename: str) -> str:
    return Path(filename).suffix.lower()


def extract_text(filename: str, file_bytes: bytes) -> str:
    extension = extension_for(filename)

    if extension == ".pdf":
        return _extract_pdf(file_bytes)
    if extension == ".docx":
        document = Document(BytesIO(file_bytes))
        paragraphs = [paragraph.text.strip() for paragraph in document.paragraphs]
        return "\n".join(text for text in paragraphs if text)
    if extension in {".txt", ".md"}:
        return file_bytes.decode("utf-8-sig")

    raise ValueError(f"Unsupported file type: {extension or 'unknown'}")


def _extract_pdf(file_bytes: bytes) -> str:
    text_parts: list[str] = []

    with fitz.open(stream=file_bytes, filetype="pdf") as pdf:
        for page_number, page in enumerate(pdf, start=1):
            # Sorting the text blocks top to bottom, then left to right, gives us the
            # normal reading order. PyMuPDF doesn't always return them in that order.
            blocks = sorted(page.get_text("blocks"), key=lambda block: (block[1], block[0]))
            text = "\n".join(
                " ".join(block[4].strip().split())
                for block in blocks
                if block[4].strip()
            ).strip()

            # Under 40 characters is basically just a page number, so it's probably a scan.
            if len(text) < 40:
                ocr_text = _ocr_page(page, page_number)
                if ocr_text is not None:
                    text = ocr_text

            if text:
                text_parts.append(f"[PAGE {page_number}]\n{text}")
                LOGGER.debug("Parsed PDF page %d: %d characters", page_number, len(text))

    return "\n\n".join(text_parts).strip()


def _ocr_page(page, page_number: int) -> Optional[str]:
    """OCRs a page that has almost no text (probably a scan). Returns None if
    Tesseract isn't installed (it isn't on Azure App Service, for example), so the
    caller keeps whatever text PyMuPDF found instead of failing the whole document."""
    pixmap = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
    image = Image.open(BytesIO(pixmap.tobytes("png")))
    try:
        return pytesseract.image_to_string(image).strip()
    except pytesseract.TesseractNotFoundError:
        LOGGER.warning("Tesseract is not installed, so page %d was not OCR'd", page_number)
        return None
