import pytest

from retrieval.answer import (
    PARAGRAPH_ANSWER_MAX_CHARS,
    SECTION_ANSWER_MAX_CHARS,
    SENTENCE_WINDOW_MAX_CHARS,
    extract_answer,
    find_quantity,
    is_quantity_question,
)
from retrieval.terms import normalize_query, stem, term_hits


class TestNormalizeQuery:
    def test_removes_stop_words_punctuation_and_single_letters(self):
        assert normalize_query("How many days of Annual-Leave can I take?") == [
            "days", "annual", "leave",
        ]

    def test_only_stop_words(self):
        assert normalize_query("What is it?") == []


class TestStem:
    @pytest.mark.parametrize("word, expected", [
        ("policies", "policy"),
        ("claims", "claim"),
        ("class", "class"),
        ("training", "train"),
        ("approved", "approv"),
        ("leave", "leav"),
        ("bus", "bus"),
        ("Days", "day"),
    ])
    def test_stem(self, word, expected):
        assert stem(word) == expected

    def test_variants_share_a_stem(self):
        assert stem("approve") == stem("approved") == stem("approves")


class TestTermHits:
    def test_counts_terms_present_by_stem(self):
        assert term_hits(["claims", "travel", "pension"], "Travel claim forms") == 2

    def test_no_terms(self):
        assert term_hits([], "anything") == 0


class TestExtractAnswer:
    def test_short_section_returned_whole(self):
        assert extract_answer(["leave"], "Line one.\n\n  Line two.  ") == "Line one.\nLine two."

    def test_best_paragraph_when_section_is_long(self):
        filler = "Unrelated filler text about other topics. " * 8
        section = f"{filler}\nSick leave is five days per year.\n{filler}"
        assert len(section) > SECTION_ANSWER_MAX_CHARS
        assert extract_answer(["sick", "leave"], section) == "Sick leave is five days per year."

    def test_sentence_window_when_paragraph_is_long(self):
        sentences = [f"Filler sentence number {i} about nothing much." for i in range(20)]
        sentences[10] = "Sick leave is five days per year."
        paragraph = " ".join(sentences)
        assert len(paragraph) > PARAGRAPH_ANSWER_MAX_CHARS
        answer = extract_answer(["sick", "leave"], paragraph + "\n" + "x" * 200)
        assert "Sick leave is five days per year." in answer
        assert len(answer) <= SENTENCE_WINDOW_MAX_CHARS
        assert answer.endswith(".")


class TestQuantityQuestions:
    @pytest.mark.parametrize("query", [
        "How many days of leave?",
        "how long is notice",
        "What is the maximum claim?",
        "Howw manyy days of leave?",
    ])
    def test_quantity_questions(self, query):
        assert is_quantity_question(query)

    @pytest.mark.parametrize("query", ["Who approves leave?", "leave", ""])
    def test_other_questions(self, query):
        assert not is_quantity_question(query)

    def test_find_quantity_prefers_sentence_matching_terms(self):
        answer = "Claims are paid within 30 days. Sick leave is up to five paid days per year."
        assert find_quantity("How many days of sick leave?", ["sick", "leave"], answer) == (
            "up to five paid days"
        )

    def test_find_quantity_none_for_non_quantity_question(self):
        assert find_quantity("Who approves leave?", ["leave"], "Five days.") is None

    def test_find_quantity_none_when_no_figure(self):
        assert find_quantity("How long is leave?", ["leave"], "Leave varies.") is None
