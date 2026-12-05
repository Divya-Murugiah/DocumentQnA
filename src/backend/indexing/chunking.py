"""Turn extracted document text into sections and size-limited chunks."""
import re
from typing import Optional

# Bump this whenever text extraction or chunking logic changes. Documents indexed
# with an older version are re-chunked once at startup; otherwise nothing is redone.
# The backend runs with auto-reload: bump it only after all other edits are saved.
INDEX_VERSION = 4

# "Owner: Finance | Version: 1.0", "Policy ID: HR-004 | Effective: ..." - document
# details, not policy content, so never used as answer text.
METADATA_LINE = re.compile(
    r"^(?=.*\b(?:owner|version|effective|review|policy id|document id)\b\s*:)(?=.*\|).{0,200}$",
    re.IGNORECASE,
)

HEADING_MAX_WORDS = 8

SENTENCE_GLUE = re.compile(
    r"(?:^|\s)(?:\d+(?:\.\d+)*\.|e\.g\.|i\.e\.|vs\.|no\.|mr\.|mrs\.|ms\.|dr\.)$",
    re.IGNORECASE,
)


def parse_metadata(content: str) -> dict:
    lines = [" ".join(line.split()).strip() for line in content.splitlines()]
    lines = [line for line in lines if line and not re.match(r"^\[PAGE \d+\]$", line)]
    metadata: dict[str, str] = {}

    first_heading = next(
        (
            index for index, line in enumerate(lines)
            if re.match(r"^\d+(?:\.\d+)*\.?\s+", line)
            or re.match(r"^#{1,6}\s+", line)
        ),
        len(lines[:8]),
    )

    for line in lines[:first_heading]:
        lower = line.lower()
        if "owner:" in lower:
            metadata["owner"] = line.split(":", 1)[-1].strip()
        if "version" in lower:
            metadata["version"] = re.sub(r".*version\s*", "", line, flags=re.I).strip(" |")
        if "effective:" in lower:
            metadata["effective"] = line.split(":", 1)[-1].strip()
        if "review:" in lower:
            metadata["review"] = line.split(":", 1)[-1].strip()

    if lines and not re.match(r"^(?:\d+(?:\.\d+)*)\.?\s+", lines[0]) and not re.match(r"^#{1,6}\s+", lines[0]):
        metadata.setdefault("title", lines[0])
    return metadata


def _looks_like_heading_text(text: str) -> bool:
    words = text.split()
    return (
        0 < len(words) <= HEADING_MAX_WORDS
        and len(text) <= 80
        and text[-1] not in ".!?:;,"
        and bool(re.search(r"[A-Za-z]{2}", text))
    )


def _match_heading(line: str) -> Optional[tuple[Optional[str], str]]:
    """Return (section_number, title) if the line is a heading, else None.

    Recognised: "5. Parental leave", "## Parental leave" and plain title-like
    lines such as "Security expectations". Numbered sub-items like
    "5.1 Eligible employees ..." are body paragraphs, not headings.
    """
    markdown = re.match(r"^#{1,6}\s+(.+)$", line)
    if markdown:
        return None, markdown.group(1).strip()

    numbered = re.match(r"^(\d+)\.?\s+(.+)$", line)
    if numbered:
        title = numbered.group(2).strip()
        return (numbered.group(1), title) if _looks_like_heading_text(title) else None

    if line[0].isupper() and _looks_like_heading_text(line):
        return None, line
    return None


def _page_lines(content: str) -> list[tuple[int, str]]:
    lines: list[tuple[int, str]] = []
    page = 1
    for raw_line in content.splitlines():
        line = " ".join(raw_line.split()).strip()
        if not line:
            continue
        page_match = re.match(r"^\[PAGE (\d+)\]$", line)
        if page_match:
            page = int(page_match.group(1))
            continue
        lines.append((page, line))
    return lines


def _remove_running_headers(lines: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """Drop page headers/footers: lines in the top 3 or bottom 2 positions of a
    page that repeat on 3+ pages (page numbers ignored, e.g. "9 / 100")."""
    by_page: dict[int, list[int]] = {}
    for index, (page, _) in enumerate(lines):
        by_page.setdefault(page, []).append(index)
    if len(by_page) < 3:
        return lines

    def key(text: str) -> str:
        return re.sub(r"\d+", "#", text.lower())

    edge_indexes: set[int] = set()
    pages_with_key: dict[str, set[int]] = {}
    for page, indexes in by_page.items():
        for index in indexes[:3] + indexes[-2:]:
            edge_indexes.add(index)
            pages_with_key.setdefault(key(lines[index][1]), set()).add(page)

    # Headers/footers are short; a long repeated paragraph is real content.
    repeated = {
        text for text, pages in pages_with_key.items()
        if len(pages) >= 3 and len(text.split()) <= 15
    }
    return [
        line for index, line in enumerate(lines)
        if not (index in edge_indexes and key(line[1]) in repeated)
    ]


def split_into_sections(content: str) -> list[dict]:
    """Group lines into sections. A heading followed directly by numbered
    sections (e.g. "POL-009 | Travel expenses" then "1. Purpose and scope")
    becomes their parent ("part") title instead of an empty section."""
    metadata = parse_metadata(content)
    metadata_lines = {value for value in metadata.values() if value}
    sections: list[dict] = []
    part: Optional[str] = None
    current = {"number": None, "title": None, "part": None, "page": 1, "paragraphs": []}

    for page, line in _remove_running_headers(_page_lines(content)):
        if line in metadata_lines or METADATA_LINE.match(line):
            continue

        heading = _match_heading(line)
        if heading:
            number, title = heading
            if current["paragraphs"]:
                sections.append(current)
            elif current["title"] and number and not current["number"]:
                # Empty plain heading directly above a numbered section.
                part = current["title"]
            current = {"number": number, "title": title, "part": part, "page": page, "paragraphs": []}
            continue

        if not current["paragraphs"]:
            current["page"] = page
        current["paragraphs"].append((page, line))

    if current["paragraphs"]:
        sections.append(current)
    return sections


def split_sentences(text: str) -> list[str]:
    sentences: list[str] = []
    for part in re.split(r"(?<=[.!?])\s+", text.strip()):
        if not part:
            continue
        # Re-join splits after "5." numbering or abbreviations such as "e.g."
        if sentences and SENTENCE_GLUE.search(sentences[-1]):
            sentences[-1] = f"{sentences[-1]} {part}"
        else:
            sentences.append(part)
    return sentences


def _split_long_paragraph(paragraph: str, chunk_size: int, chunk_overlap: int) -> list[str]:
    """Split at sentence boundaries; overlap is whole trailing sentences up to chunk_overlap chars."""
    pieces: list[str] = []
    current: list[str] = []
    for sentence in split_sentences(paragraph):
        if current and len(" ".join(current + [sentence])) > chunk_size:
            pieces.append(" ".join(current))
            overlap: list[str] = []
            for previous in reversed(current):
                if len(" ".join([previous] + overlap)) > chunk_overlap:
                    break
                overlap.insert(0, previous)
            current = overlap
        current.append(sentence)
    if current:
        pieces.append(" ".join(current))
    return pieces


def chunk_paragraphs(
    paragraphs: list[tuple[int, str]],
    chunk_size: int,
    chunk_overlap: int,
) -> list[tuple[int, str]]:
    """Pack whole paragraphs into chunks; never cut a sentence in half."""
    chunks: list[tuple[int, str]] = []
    current: list[str] = []
    current_page = 1

    def flush() -> None:
        nonlocal current
        if current:
            chunks.append((current_page, "\n".join(current)))
            current = []

    for page, paragraph in paragraphs:
        if len(paragraph) > chunk_size:
            flush()
            for piece in _split_long_paragraph(paragraph, chunk_size, chunk_overlap):
                chunks.append((page, piece))
            continue

        if current and len("\n".join(current + [paragraph])) > chunk_size:
            flush()
        if not current:
            current_page = page
        current.append(paragraph)

    flush()
    return chunks
