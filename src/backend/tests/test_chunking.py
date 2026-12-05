import pytest

from indexing import chunking
from indexing.chunking import (
    METADATA_LINE,
    chunk_paragraphs,
    parse_metadata,
    split_into_sections,
    split_sentences,
)


class TestParseMetadata:
    def test_reads_header_fields_before_first_heading(self):
        content = (
            "Expense Policy\n"
            "Owner: Finance\n"
            "Version 1.3\n"
            "Effective: 2026-01-01\n"
            "Review: 2027-01-01\n"
            "1. Purpose\n"
            "Owner: someone else\n"
        )
        assert parse_metadata(content) == {
            "title": "Expense Policy",
            "owner": "Finance",
            "version": "1.3",
            "effective": "2026-01-01",
            "review": "2027-01-01",
        }

    def test_page_markers_are_ignored(self):
        assert parse_metadata("[PAGE 1]\nHandbook\n1. Intro\nText")["title"] == "Handbook"

    @pytest.mark.parametrize("first_line", ["1. Purpose", "## Purpose"])
    def test_no_title_when_document_starts_with_heading(self, first_line):
        assert "title" not in parse_metadata(f"{first_line}\nBody text.")

    def test_empty_content(self):
        assert parse_metadata("") == {}


class TestMetadataLine:
    @pytest.mark.parametrize("line", [
        "Owner: Finance | Version: 1.0",
        "Policy ID: HR-004 | Effective: 2026-01-01",
    ])
    def test_matches_document_detail_lines(self, line):
        assert METADATA_LINE.match(line)

    @pytest.mark.parametrize("line", [
        "Owner: Finance",  # no separator
        "Travel | Expenses",  # no field label
    ])
    def test_ignores_other_lines(self, line):
        assert not METADATA_LINE.match(line)


class TestMatchHeading:
    @pytest.mark.parametrize("line, expected", [
        ("## Parental leave", (None, "Parental leave")),
        ("5. Parental leave", ("5", "Parental leave")),
        ("5 Parental leave", ("5", "Parental leave")),
        ("Security expectations", (None, "Security expectations")),
    ])
    def test_headings(self, line, expected):
        assert chunking._match_heading(line) == expected

    @pytest.mark.parametrize("line", [
        "5.1 Eligible employees receive leave.",
        "Employees must submit requests in advance.",
        "lowercase heading",
        "1. This numbered line is far too long to be treated as a heading by the parser",
        "A: B",
        "12",
    ])
    def test_body_lines(self, line):
        assert chunking._match_heading(line) is None


class TestPageLines:
    def test_tracks_page_numbers_and_normalises_whitespace(self):
        content = "intro\n[PAGE 2]\n  two   words \n\n[PAGE 3]\nthree"
        assert chunking._page_lines(content) == [(1, "intro"), (2, "two words"), (3, "three")]


class TestRemoveRunningHeaders:
    def test_drops_lines_repeated_at_page_edges(self):
        bodies = ["Annual leave rules.", "Sick leave rules.", "Travel claim rules."]
        lines = []
        for page, body in enumerate(bodies, start=1):
            lines += [
                (page, "ACME Handbook"),
                (page, body),
                (page, f"Page {page} of 3"),
            ]
        kept = chunking._remove_running_headers(lines)
        assert [text for _, text in kept] == bodies

    def test_fewer_than_three_pages_untouched(self):
        lines = [(1, "Header"), (2, "Header")]
        assert chunking._remove_running_headers(lines) == lines

    def test_long_repeated_paragraphs_are_kept(self):
        long_text = " ".join(["word"] * 20)
        lines = [(page, long_text) for page in range(1, 4)]
        assert chunking._remove_running_headers(lines) == lines


class TestSplitIntoSections:
    def test_numbered_sections_get_parent_part_title(self):
        content = (
            "Handbook\n"
            "POL-009 | Travel expenses\n"
            "1. Purpose and scope\n"
            "This policy covers business travel.\n"
            "2. Claims\n"
            "Submit claims within 30 days.\n"
        )
        sections = split_into_sections(content)
        assert [(s["number"], s["title"], s["part"]) for s in sections] == [
            ("1", "Purpose and scope", "POL-009 | Travel expenses"),
            ("2", "Claims", "POL-009 | Travel expenses"),
        ]
        assert sections[1]["paragraphs"] == [(1, "Submit claims within 30 days.")]

    def test_metadata_lines_and_title_are_skipped(self):
        content = "Leave Policy\nOwner: HR | Version: 2.0\n1. Annual leave\nTwenty days per year."
        sections = split_into_sections(content)
        assert len(sections) == 1
        assert sections[0]["paragraphs"] == [(1, "Twenty days per year.")]

    def test_section_page_is_first_body_page(self):
        content = "1. Intro\n[PAGE 4]\nBody on page four."
        assert split_into_sections(content)[0]["page"] == 4

    def test_text_without_headings_is_one_section(self):
        sections = split_into_sections("just some lowercase text.\nmore text here.")
        assert len(sections) == 1
        assert sections[0]["title"] is None

    def test_empty_heading_followed_by_heading_is_dropped(self):
        sections = split_into_sections("## First\n## Second\nbody text.")
        assert [s["title"] for s in sections] == ["Second"]


class TestSplitSentences:
    def test_basic_split(self):
        assert split_sentences("One. Two! Three?") == ["One.", "Two!", "Three?"]

    def test_rejoins_numbering_and_abbreviations(self):
        text = "See 5. Leave rules apply e.g. annual leave. Next sentence."
        assert split_sentences(text) == [
            "See 5. Leave rules apply e.g. annual leave.",
            "Next sentence.",
        ]

    def test_empty(self):
        assert split_sentences("   ") == []


class TestChunkParagraphs:
    def test_packs_short_paragraphs_together(self):
        paragraphs = [(1, "a" * 10), (1, "b" * 10), (2, "c" * 10)]
        assert chunk_paragraphs(paragraphs, chunk_size=25, chunk_overlap=0) == [
            (1, "a" * 10 + "\n" + "b" * 10),
            (2, "c" * 10),
        ]

    def test_long_paragraph_split_on_sentences_with_overlap(self):
        words = ["one", "two", "three", "four", "five", "six"]
        paragraph = " ".join(f"This is sentence {word}." for word in words)
        chunks = chunk_paragraphs([(3, paragraph)], chunk_size=60, chunk_overlap=30)
        assert len(chunks) > 1
        assert all(page == 3 for page, _ in chunks)
        # Check the overlap: every chunk after the first should start with the last sentence of the one before.
        for (_, previous), (_, current) in zip(chunks, chunks[1:]):
            last_sentence = split_sentences(previous)[-1]
            assert current.startswith(last_sentence)
        # And no sentence should ever be cut in half.
        for _, text in chunks:
            assert text.endswith(".")

    def test_long_paragraph_flushes_pending_chunk(self):
        long_paragraph = "First sentence here. " * 5
        chunks = chunk_paragraphs([(1, "short"), (1, long_paragraph.strip())], 40, 0)
        assert chunks[0] == (1, "short")

    def test_empty(self):
        assert chunk_paragraphs([], 100, 10) == []
