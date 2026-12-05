"""Trims a matched section down to just the answer, and pulls out any quantities."""
import difflib
import re
from typing import Optional

from indexing.chunking import split_sentences
from retrieval.terms import term_hits

# How much to return: the whole section if it's short. If not, the best paragraph.
# If that's still too long, a few whole sentences around the best-matching one.
SECTION_ANSWER_MAX_CHARS = 600
PARAGRAPH_ANSWER_MAX_CHARS = 500
SENTENCE_WINDOW_MAX_CHARS = 400

NUMBER_WORDS = (
    "one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|"
    "fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|"
    "fifty|sixty|half"
)
QUANTITY_PATTERN = re.compile(
    rf"\b(?:(?:up to|at least|a maximum of|maximum of|a minimum of|minimum of|no more than|"
    rf"no less than|within)\s+)?(?:\d+(?:\.\d+)?|{NUMBER_WORDS})"
    r"(?:\s+(?:calendar|business|working|consecutive|paid|unpaid|full|part))*"
    r"\s+(?:days?|weeks?|months?|years?|hours?|minutes?)\b",
    re.IGNORECASE,
)
QUANTITY_QUESTION = re.compile(
    r"^\s*(?:how\s+(?:many|much|long|soon|often)|what\s+is\s+the\s+(?:number|amount|maximum|minimum|notice))",
    re.IGNORECASE,
)


def extract_answer(terms: list[str], section_text: str) -> str:
    """Cuts a section down to the part that answers the question (see the limits above).
    When two paragraphs or sentences match equally well, the earlier one wins."""
    paragraphs = [paragraph.strip() for paragraph in section_text.split("\n") if paragraph.strip()]
    if len(section_text) <= SECTION_ANSWER_MAX_CHARS:
        return "\n".join(paragraphs)

    best_paragraph = max(
        enumerate(paragraphs),
        key=lambda item: (term_hits(terms, item[1]), -item[0]),
    )[1]
    if len(best_paragraph) <= PARAGRAPH_ANSWER_MAX_CHARS:
        return best_paragraph

    sentences = split_sentences(best_paragraph)
    best_index = max(
        range(len(sentences)),
        key=lambda index: (term_hits(terms, sentences[index]), -index),
    )
    # Grow the window one sentence at a time on each side until it's full, so the
    # answer keeps its context instead of being one sentence on its own.
    start = end = best_index
    total = len(sentences[best_index])
    while True:
        grew = False
        if end + 1 < len(sentences) and total + len(sentences[end + 1]) + 1 <= SENTENCE_WINDOW_MAX_CHARS:
            end += 1
            total += len(sentences[end]) + 1
            grew = True
        if start > 0 and total + len(sentences[start - 1]) + 1 <= SENTENCE_WINDOW_MAX_CHARS:
            start -= 1
            total += len(sentences[start]) + 1
            grew = True
        if not grew:
            break
    return " ".join(sentences[start:end + 1])


def is_quantity_question(query: str) -> bool:
    if QUANTITY_QUESTION.match(query):
        return True
    # Be forgiving of typos like "Howw manyy days ...".
    words = re.findall(r"[a-z]+", query.lower())
    return (
        len(words) >= 2
        and bool(difflib.get_close_matches(words[0], ["how"], n=1, cutoff=0.75))
        and bool(difflib.get_close_matches(words[1], ["many", "much", "long", "soon", "often"], n=1, cutoff=0.75))
    )


def find_quantity(query: str, terms: list[str], answer: str) -> Optional[str]:
    """For "how many" or "how long" questions, pulls out the amount - something like "up to three days"."""
    if not is_quantity_question(query):
        return None
    sentences = split_sentences(answer.replace("\n", " "))
    ranked = sorted(
        range(len(sentences)),
        key=lambda index: (-term_hits(terms, sentences[index]), index),
    )
    for index in ranked:
        quantity = QUANTITY_PATTERN.search(sentences[index])
        if quantity:
            return quantity.group(0)
    return None
