from io import BytesIO
from pathlib import Path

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
            blocks = sorted(page.get_text("blocks"), key=lambda block: (block[1], block[0]))
            text = "\n".join(
                " ".join(block[4].strip().split())
                for block in blocks
                if block[4].strip()
            ).strip()

            if len(text) < 40:
                pixmap = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
                image = Image.open(BytesIO(pixmap.tobytes("png")))
                text = pytesseract.image_to_string(image).strip()

            if text:
                text_parts.append(f"[PAGE {page_number}]\n{text}")
                LOGGER.debug("Parsed PDF page %d: %d characters", page_number, len(text))

    return "\n\n".join(text_parts).strip()
