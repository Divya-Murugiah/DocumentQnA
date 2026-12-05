"""Keyword search over indexed sections: FTS5 candidates, IDF-weighted scoring,
section selection and answer extraction."""
import difflib
import json
import logging
import math
import re
import sqlite3
from typing import Callable, Optional

from retrieval.answer import extract_answer, find_quantity, is_quantity_question
from retrieval.terms import STOP_WORDS, normalize_query, stem, term_hits

LOGGER = logging.getLogger("document-qna.search")

_SEARCH_SQL = """
    SELECT d.id AS document_id, d.filename, d.mime_type, d.uploaded_at,
           d.metadata AS document_metadata,
           c.id AS chunk_id, c.chunk_index, c.content AS chunk_content,
           c.section_id, c.page_number,
           s.section_number, s.title AS section_title, s.part_title,
           s.page_number AS section_page, s.content AS section_content,
           bm25(chunks_fts) AS bm25_score
    FROM chunks_fts
    JOIN chunks c ON c.id = CAST(chunks_fts.chunk_id AS INTEGER)
    JOIN documents d ON d.id = c.document_id
    LEFT JOIN sections s ON s.id = c.section_id
    WHERE chunks_fts MATCH ?
    ORDER BY bm25_score
    LIMIT ?
"""


def _document_title(metadata_json: Optional[str]) -> str:
    try:
        return str(json.loads(metadata_json or "{}").get("title") or "")
    except (TypeError, ValueError):
        return ""


def _term_in_index(connection: sqlite3.Connection, term: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM chunks_fts WHERE chunks_fts MATCH ? LIMIT 1",
        (f'"{term}"',),
    ).fetchone()
    return row is not None


def _relevance_scores(
    terms: list[str], weights: dict[str, float], part: str, title: str, body: str,
) -> tuple[float, float]:
    """Return (context, specific) weighted match scores.

    context:  question words found in the parent title ("Travel expenses"); these
              pick the right policy but are shared by all of its sections.
    specific: the remaining words found in this section; a heading match counts
              double. This is what picks the right section within a policy.
    """
    def stem_sequence(text: str) -> list[str]:
        return [
            stem(word) for word in re.findall(r"[a-z0-9]+", text.lower())
            if word not in STOP_WORDS
        ]

    part_stems = set(stem_sequence(part))
    title_stems = set(stem_sequence(title))
    body_sequence = stem_sequence(f"{title} {body}")
    body_stems = set(body_sequence)

    context = specific = 0.0
    for term in terms:
        term_stem = stem(term)
        if term_stem in title_stems:
            specific += 2 * weights[term]
        elif term_stem in part_stems:
            context += weights[term]
        elif term_stem in body_stems:
            specific += weights[term]

    # Phrase bonus: question words that appear side by side in the section
    # ("maintains leave records") beat the same words scattered apart.
    # Order is ignored ("claim travel" matches "travel claims"). A phrase made
    # only of parent-title words ("travel expenses") is shared by every section
    # of that policy, so it doesn't help choose between them.
    adjacent_pairs = {
        frozenset(pair) for pair in zip(body_sequence, body_sequence[1:]) if pair[0] != pair[1]
    }
    for first, second in zip(terms, terms[1:]):
        first_stem, second_stem = stem(first), stem(second)
        if first_stem in part_stems and second_stem in part_stems:
            continue
        if frozenset((first_stem, second_stem)) in adjacent_pairs:
            specific += (weights[first] + weights[second]) / 2
    return context, specific


class SearchIndex:
    """Searches the sections/chunks tables. Caches the corpus vocabulary; call
    invalidate() whenever documents are added, replaced or deleted."""

    def __init__(self, connect: Callable[[], sqlite3.Connection]) -> None:
        self._connect = connect
        self._vocabulary: Optional[list[str]] = None
        self._section_stems: list[set[str]] = []

    def invalidate(self) -> None:
        self._vocabulary = None

    def _get_vocabulary(self, connection: sqlite3.Connection) -> list[str]:
        if self._vocabulary is None:
            words: set[str] = set()
            section_stems: list[set[str]] = []
            for row in connection.execute("SELECT part_title, title, content FROM sections"):
                section_words = re.findall(
                    r"[a-z0-9]+",
                    f"{row['part_title'] or ''} {row['title'] or ''} {row['content']}".lower(),
                )
                words.update(section_words)
                section_stems.append({stem(word) for word in section_words})
            self._section_stems = section_stems
            self._vocabulary = sorted(words)
        return self._vocabulary

    def _term_weights(self, connection: sqlite3.Connection, terms: list[str]) -> dict[str, float]:
        """Rarer words carry more weight: "leave" in every section of a leave policy
        says little, "annual" in one section says a lot (inverse document frequency)."""
        self._get_vocabulary(connection)
        total = max(len(self._section_stems), 1)
        weights = {}
        for term in terms:
            term_stem = stem(term)
            frequency = sum(1 for stems in self._section_stems if term_stem in stems)
            weights[term] = math.log(1 + total / max(frequency, 1))
        return weights

    def _resolve_terms(self, connection: sqlite3.Connection, terms: list[str]) -> tuple[list[str], list[str]]:
        """Return (usable_terms, missing_terms). Typos are corrected to a document word."""
        resolved: list[str] = []
        missing: list[str] = []
        for term in terms:
            if _term_in_index(connection, term):
                resolved.append(term)
                continue
            correction = None
            if len(term) >= 5:
                candidates = [word for word in self._get_vocabulary(connection) if len(word) >= 5]
                matches = difflib.get_close_matches(term, candidates, n=1, cutoff=0.75)
                correction = matches[0] if matches else None
            if correction:
                LOGGER.debug("Typo correction: %s -> %s", term, correction)
                resolved.append(correction)
            elif len(term) <= 2 or difflib.get_close_matches(term, STOP_WORDS, n=1, cutoff=0.85):
                # A misspelt question word ("takenn", "manyy"): ignore it like the
                # correctly spelt version instead of reporting it as missing.
                LOGGER.debug("Ignoring misspelt stop word: %s", term)
            else:
                missing.append(term)
        return resolved, missing

    def search(self, query: str, limit: int = 10) -> tuple[list[dict], list[str]]:
        """Return (results, missing_terms).

        If any meaningful question word appears in no indexed document (after typo
        correction), nothing is returned and the missing words are reported, rather
        than guessing from the remaining common words.
        """
        terms = normalize_query(query)
        if not terms:
            LOGGER.debug("Relevance validation: no meaningful query terms")
            return [], []

        with self._connect() as connection:
            terms, missing = self._resolve_terms(connection, terms)
            if missing:
                LOGGER.debug("Terms not in any document: %s", missing)
                return [], missing

            # Large candidate pool: a 100-policy handbook repeats much of its wording.
            pool = max(limit * 10, 50)
            # Chunks with every keyword first, then chunks with any keyword: a
            # section can answer the question without repeating every word of it
            # (e.g. "apply" for annual leave), so scoring below decides.
            fts_query = " AND ".join(f'"{term}"' for term in terms)
            LOGGER.debug("FTS5 query construction: %s", fts_query)
            rows = connection.execute(_SEARCH_SQL, (fts_query, pool)).fetchall()

            if len(terms) > 1:
                any_query = " OR ".join(f'"{term}"' for term in terms)
                LOGGER.debug("FTS5 any-term query: %s", any_query)
                seen_chunks = {row["chunk_id"] for row in rows}
                rows += [
                    row for row in connection.execute(_SEARCH_SQL, (any_query, pool)).fetchall()
                    if row["chunk_id"] not in seen_chunks
                ]

            weights = self._term_weights(connection, terms)

        # One result per section, keeping its best-ranked chunk.
        candidates: list[dict] = []
        seen_sections: set[tuple] = set()
        for row in rows:
            key = (row["document_id"], row["section_id"] or f"chunk-{row['chunk_id']}")
            if key in seen_sections:
                continue
            seen_sections.add(key)
            match = dict(row)
            match["section_text"] = match["section_content"] or match["chunk_content"]
            # Words from the document's own title ("Data Retention Policy") and the
            # parent title ("POL-009 | Travel expenses") identify the document, not
            # a section, so they count as shared context for all of its sections.
            context_titles = f"{_document_title(match['document_metadata'])} {match['part_title'] or ''}"
            title = match["section_title"] or ""
            match["coverage"] = term_hits(
                terms, f"{context_titles} {title} {match['section_text']}"
            )
            match["context"], match["specific"] = _relevance_scores(
                terms, weights, context_titles, title, match["section_text"]
            )
            match["score"] = match["context"] + match["specific"]
            candidates.append(match)

        # Must contain at least half of the question's keywords to count at all.
        candidates = [match for match in candidates if match["coverage"] / len(terms) >= 0.5]
        if not candidates:
            LOGGER.debug("Relevance validation: no section covers half the query terms")
            return [], []

        candidates.sort(key=lambda match: -match["score"])
        best_score = candidates[0]["score"]
        LOGGER.debug(
            "Section scores: %s",
            [(m["part_title"], m["section_title"], round(m["context"], 2), round(m["specific"], 2))
             for m in candidates[:15]],
        )

        # Group sections by their parent (e.g. one policy in a handbook). Keep
        # parents that score nearly as well as the best; within each, keep only
        # the sections whose own words match best - not every section that merely
        # shares the policy title.
        groups: dict[tuple, list[dict]] = {}
        for match in candidates:
            groups.setdefault((match["document_id"], match["part_title"]), []).append(match)

        def pick_sections(members: list[dict], score_floor: float) -> list[dict]:
            best_specific = max(match["specific"] for match in members)
            if best_specific == 0:
                return [members[0]]
            return [
                match for match in members
                if match["specific"] >= 0.75 * best_specific and match["score"] >= score_floor
            ]

        top_document = candidates[0]["document_id"]
        top_coverage = candidates[0]["coverage"]
        selected: list[dict] = []

        # Best document: parents scoring nearly as well as the best answer.
        for (document_id, _), members in groups.items():
            if document_id == top_document and members[0]["score"] >= 0.75 * best_score:
                selected.extend(pick_sections(members, 0.75 * best_score))

        # Other documents covering the same topic: their single best parent, if it
        # matches as many of the question's keywords as the top answer. Scores
        # aren't compared across documents - a heading in one file and a policy
        # title in another weigh differently even when both answer the question.
        best_group_per_document: dict[int, list[dict]] = {}
        for (document_id, _), members in groups.items():
            if document_id == top_document:
                continue
            current = best_group_per_document.get(document_id)
            if current is None or members[0]["score"] > current[0]["score"]:
                best_group_per_document[document_id] = members
        for members in best_group_per_document.values():
            if members[0]["coverage"] >= top_coverage:
                selected.extend(pick_sections(members, 0.75 * members[0]["score"]))

        # Best document first, then the others, each by score.
        selected.sort(key=lambda match: (match["document_id"] != top_document, -match["score"]))

        results = []
        for match in selected:
            excerpt = extract_answer(terms, match["section_text"])
            results.append({
                "document_id": match["document_id"],
                "filename": match["filename"],
                "mime_type": match["mime_type"],
                "uploaded_at": match["uploaded_at"],
                "chunk_id": match["chunk_id"],
                "chunk_index": match["chunk_index"],
                "section_number": match["section_number"],
                "section_title": match["section_title"],
                "part_title": match["part_title"],
                "page_number": match["section_page"] or match["page_number"],
                "excerpt": excerpt,
                "highlight": find_quantity(query, terms, excerpt),
                "bm25_score": match["bm25_score"],
            })
            if len(results) >= limit:
                break

        # "How long / how many" questions need a figure: if some sections contain
        # one, drop those that don't (e.g. a scope section that merely lists
        # "backups" loses to "Backups are retained for 35 days").
        if is_quantity_question(query) and any(result["highlight"] for result in results):
            results = [result for result in results if result["highlight"]]

        LOGGER.debug("Final extracted answers for %r: %s", query, results)
        return results, []
