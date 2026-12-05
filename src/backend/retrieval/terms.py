"""Query normalisation and light stemming shared by search and answer extraction."""
import logging
import re

LOGGER = logging.getLogger("document-qna.search")

STOP_WORDS = {
    "a", "an", "and", "are", "as", "at", "be", "for", "from", "i",
    "in", "is", "it", "of", "on", "or", "the", "to", "was", "were",
    "with", "working", "work", "what", "when", "where", "which", "who",
    "how", "can", "could", "do", "does", "doing", "has", "have", "had",
    # Question phrasing that rarely appears in policy text; without these a
    # question like "How many days..." would be rejected as "not mentioned".
    "many", "much", "long", "often", "soon", "take", "taken", "get", "give",
    "need", "needs", "should", "would", "will", "must", "may", "might", "shall",
    "am", "my", "me", "we", "our", "us", "you", "your", "they", "their", "there",
    "any", "this", "that", "these", "those", "about", "by", "if", "than", "then",
    "tell", "explain", "describe", "know", "please", "allowed", "allow",
    "needed", "want", "wants", "wanted", "require", "required", "requires",
    "happen", "happens", "happened", "keep", "kept",
}


def normalize_query(query: str) -> list[str]:
    lowered = query.lower()
    lowered = re.sub(r"[^a-z0-9]+", " ", lowered)
    terms = [term for term in lowered.split() if len(term) > 1]
    LOGGER.debug("Query normalisation: %r -> %s", query, terms)

    content_terms = [term for term in terms if term not in STOP_WORDS]
    LOGGER.debug("Stop word removal: %s", content_terms)
    return content_terms


def stem(word: str) -> str:
    word = word.lower()
    if len(word) > 4 and word.endswith("ies"):
        word = word[:-3] + "y"
    elif len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    if len(word) > 5 and word.endswith("ing"):
        word = word[:-3]
    elif len(word) > 4 and word.endswith("ed"):
        word = word[:-2]
    if len(word) > 3 and word.endswith("e"):
        word = word[:-1]
    return word


def term_hits(terms: list[str], text: str) -> int:
    words = {stem(word) for word in re.findall(r"[a-z0-9]+", text.lower())}
    return sum(1 for term in terms if stem(term) in words)
