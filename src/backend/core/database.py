"""SQLite storage for documents, their sections and chunks.

The chunking code is in indexing/chunking.py (that's also where INDEX_VERSION
lives), search is in retrieval/, and the job queue is in core/jobs.py.
"""
import json
import logging
import sqlite3
from pathlib import Path
from typing import Optional

from core.jobs import JobQueueMixin
from indexing.chunking import INDEX_VERSION, chunk_paragraphs, parse_metadata, split_into_sections
from retrieval.search import SearchIndex
from retrieval.terms import normalize_query

LOGGER = logging.getLogger("document-qna.database")


class DocumentDatabase(JobQueueMixin):
    """One SQLite file holds everything: documents, sections, chunks, the full-text
    index and the job queue. Keeping it all in one file is what lets a re-upload
    swap the old version for the new one in a single transaction."""

    def __init__(self, db_path: str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._search_index = SearchIndex(self._connect)
        self._initialize()
        self.ensure_columns()

    def _connect(self) -> sqlite3.Connection:
        # A fresh connection per call, since the API and the worker run on different
        # threads. The long timeout lets a reader wait out the worker's writes.
        connection = sqlite3.connect(self.db_path, timeout=30)
        connection.row_factory = sqlite3.Row
        return connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS documents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    filename TEXT NOT NULL,
                    stored_path TEXT NOT NULL,
                    mime_type TEXT,
                    size_bytes INTEGER NOT NULL,
                    content_hash TEXT,
                    uploaded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    metadata TEXT
                );

                CREATE TABLE IF NOT EXISTS indexing_jobs (
                    id TEXT PRIMARY KEY,
                    filename TEXT NOT NULL,
                    stored_path TEXT NOT NULL,
                    mime_type TEXT,
                    size_bytes INTEGER NOT NULL,
                    content_hash TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    progress INTEGER NOT NULL DEFAULT 10,
                    message TEXT NOT NULL,
                    document_id INTEGER,
                    error TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS sections (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    document_id INTEGER NOT NULL,
                    section_index INTEGER NOT NULL,
                    section_number TEXT,
                    title TEXT,
                    part_title TEXT,
                    page_number INTEGER NOT NULL DEFAULT 1,
                    content TEXT NOT NULL,
                    FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS chunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    document_id INTEGER NOT NULL,
                    chunk_index INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    section_number TEXT,
                    section_title TEXT,
                    subsection_title TEXT,
                    page_number INTEGER NOT NULL DEFAULT 1,
                    section_id INTEGER,
                    FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE,
                    UNIQUE(document_id, chunk_index)
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                    chunk_id UNINDEXED,
                    document_id UNINDEXED,
                    content,
                    tokenize='porter unicode61'
                );
                """
            )

    def ensure_columns(self) -> None:
        """A small home-made migration step. Databases created by older versions of
        the app are missing some columns, so we add them here instead of making
        people delete their data. It also rebuilds the full-text index if it was
        created before we switched to the Porter stemmer."""
        with self._connect() as connection:
            document_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(documents)").fetchall()
            }
            if "content_hash" not in document_columns:
                connection.execute("ALTER TABLE documents ADD COLUMN content_hash TEXT")
            if "metadata" not in document_columns:
                connection.execute("ALTER TABLE documents ADD COLUMN metadata TEXT")
            if "index_version" not in document_columns:
                connection.execute("ALTER TABLE documents ADD COLUMN index_version INTEGER")

            section_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(sections)").fetchall()
            }
            if "part_title" not in section_columns:
                connection.execute("ALTER TABLE sections ADD COLUMN part_title TEXT")

            chunk_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(chunks)").fetchall()
            }
            for column_name, column_sql in {
                "section_number": "TEXT",
                "section_title": "TEXT",
                "subsection_title": "TEXT",
                "page_number": "INTEGER NOT NULL DEFAULT 1",
                "section_id": "INTEGER",
            }.items():
                if column_name not in chunk_columns:
                    connection.execute(f"ALTER TABLE chunks ADD COLUMN {column_name} {column_sql}")

            fts_schema = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='chunks_fts'"
            ).fetchone()
            fts_schema_text = fts_schema["sql"] if fts_schema else ""

            if "porter" not in fts_schema_text.lower():
                chunk_rows = connection.execute(
                    "SELECT id, document_id, content FROM chunks"
                ).fetchall()
                connection.execute("DROP TABLE chunks_fts")
                connection.execute(
                    """
                    CREATE VIRTUAL TABLE chunks_fts USING fts5(
                        chunk_id UNINDEXED,
                        document_id UNINDEXED,
                        content,
                        tokenize='porter unicode61'
                    )
                    """
                )
                for chunk in chunk_rows:
                    connection.execute(
                        "INSERT INTO chunks_fts(chunk_id, document_id, content) VALUES (?, ?, ?)",
                        (str(chunk["id"]), str(chunk["document_id"]), chunk["content"]),
                    )
                LOGGER.info("Rebuilt chunks_fts with Porter tokenizer")

    # --- documents ---
    def find_document_by_hash(self, filename: str, content_hash: str) -> Optional[dict]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM documents WHERE filename = ? AND content_hash = ? ORDER BY id DESC LIMIT 1",
                (filename, content_hash),
            ).fetchone()
            return dict(row) if row else None

    def replace_document(
        self,
        filename: str,
        stored_path: str,
        mime_type: str,
        size_bytes: int,
        content: str,
        content_hash: str,
        chunk_size: int,
        chunk_overlap: int,
        force: bool = False,
    ) -> int:
        """Saves a document and its sections and chunks, and returns its id.

        A file with the same name as an existing document is treated as a new version
        of it: the old sections and chunks are thrown away and the new ones written
        in the same transaction, so a search never sees half of each. Pass force=True
        to re-chunk a document even when its content hasn't changed (used after an
        INDEX_VERSION bump).
        """
        existing = self.find_document_by_hash(filename, content_hash)
        if existing and existing.get("index_version") == INDEX_VERSION and not force:
            return existing["id"]

        old_stored_paths: list[str] = []
        metadata = json.dumps(parse_metadata(content))
        with self._connect() as connection:
            old_rows = connection.execute(
                "SELECT id, stored_path FROM documents WHERE filename = ? ORDER BY id DESC",
                (filename,),
            ).fetchall()

            if old_rows:
                # Reuse the newest row so the document keeps the same id when it's
                # re-uploaded or re-indexed, and clean out any older duplicates.
                document_id = old_rows[0]["id"]
                for old_row in old_rows:
                    if old_row["stored_path"]:
                        old_stored_paths.append(old_row["stored_path"])
                    self._delete_chunks(connection, old_row["id"])
                    if old_row["id"] != document_id:
                        connection.execute("DELETE FROM documents WHERE id = ?", (old_row["id"],))

                connection.execute(
                    """
                    UPDATE documents
                    SET stored_path = ?, mime_type = ?, size_bytes = ?,
                        uploaded_at = CASE WHEN content_hash IS ? THEN uploaded_at
                                           ELSE CURRENT_TIMESTAMP END,
                        content_hash = ?, metadata = ?, index_version = ?
                    WHERE id = ?
                    """,
                    (stored_path, mime_type, size_bytes, content_hash,
                     content_hash, metadata, INDEX_VERSION, document_id),
                )
            else:
                cursor = connection.execute(
                    """
                    INSERT INTO documents
                        (filename, stored_path, mime_type, size_bytes,
                         content_hash, metadata, index_version)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (filename, stored_path, mime_type, size_bytes,
                     content_hash, metadata, INDEX_VERSION),
                )
                document_id = cursor.lastrowid

            self._write_sections(connection, document_id, content, chunk_size, chunk_overlap)

        self._search_index.invalidate()

        # Old files are only removed once the new version is safely committed.
        for old_stored_path in old_stored_paths:
            old_path = Path(old_stored_path)
            if old_path != Path(stored_path) and old_path.exists():
                old_path.unlink()

        return document_id

    @staticmethod
    def _write_sections(
        connection: sqlite3.Connection,
        document_id: int,
        content: str,
        chunk_size: int,
        chunk_overlap: int,
    ) -> None:
        # We store each whole section (that's what gets shown as the answer) and the
        # smaller chunks inside it (that's what the keyword search matches against).
        # Every chunk points back to its section through section_id.
        chunk_index = 0
        for section_index, section in enumerate(split_into_sections(content)):
            section_text = "\n".join(text for _, text in section["paragraphs"])
            section_cursor = connection.execute(
                """
                INSERT INTO sections
                    (document_id, section_index, section_number, title, part_title,
                     page_number, content)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (document_id, section_index, section["number"], section["title"],
                 section["part"], section["page"], section_text),
            )
            section_id = section_cursor.lastrowid

            for page_number, chunk_text in chunk_paragraphs(
                section["paragraphs"], chunk_size, chunk_overlap
            ):
                chunk_cursor = connection.execute(
                    """
                    INSERT INTO chunks
                        (document_id, chunk_index, content, section_number,
                         section_title, page_number, section_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (document_id, chunk_index, chunk_text, section["number"],
                     section["title"], page_number, section_id),
                )
                # Headings are indexed with the text, so searching "study leave" still
                # finds the "Study leave" section when the body words it differently.
                fts_text = "\n".join(
                    part for part in (section["part"], section["title"], chunk_text) if part
                )
                connection.execute(
                    "INSERT INTO chunks_fts(chunk_id, document_id, content) VALUES (?, ?, ?)",
                    (str(chunk_cursor.lastrowid), str(document_id), fts_text),
                )
                chunk_index += 1

    @staticmethod
    def _delete_chunks(connection: sqlite3.Connection, document_id: int) -> None:
        connection.execute("DELETE FROM chunks_fts WHERE document_id = ?", (str(document_id),))
        connection.execute("DELETE FROM chunks WHERE document_id = ?", (document_id,))
        connection.execute("DELETE FROM sections WHERE document_id = ?", (document_id,))

    def list_outdated_documents(self) -> list[dict]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT id, filename, stored_path, mime_type FROM documents
                WHERE index_version IS NULL OR index_version != ?
                """,
                (INDEX_VERSION,),
            ).fetchall()
            return [dict(row) for row in rows]

    def list_documents(self) -> list[dict]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT d.id, d.filename, d.stored_path, d.mime_type,
                       d.size_bytes, d.uploaded_at,
                       COUNT(c.id) AS chunk_count
                FROM documents d
                LEFT JOIN chunks c ON c.document_id = d.id
                GROUP BY d.id
                ORDER BY d.uploaded_at DESC
                """
            ).fetchall()
            return [dict(row) for row in rows]

    def get_document(self, document_id: int) -> Optional[dict]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id, filename, stored_path FROM documents WHERE id = ?",
                (document_id,),
            ).fetchone()
            return dict(row) if row else None

    def find_document_by_filename(self, filename: str) -> Optional[dict]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id, filename, stored_path FROM documents WHERE filename = ? ORDER BY id DESC LIMIT 1",
                (filename,),
            ).fetchone()
            return dict(row) if row else None

    def delete_document(self, document_id: int) -> Optional[dict]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id, filename, stored_path FROM documents WHERE id = ?",
                (document_id,),
            ).fetchone()
            if not row:
                return None

            self._delete_chunks(connection, document_id)
            connection.execute("DELETE FROM documents WHERE id = ?", (document_id,))

        self._search_index.invalidate()
        return dict(row)

    # --- search ---
    @staticmethod
    def normalize_query(query: str) -> list[str]:
        return normalize_query(query)

    def search(self, query: str, limit: int = 10) -> tuple[list[dict], list[str]]:
        """Returns (results, missing_terms). The real work is in retrieval.search.SearchIndex.search."""
        return self._search_index.search(query, limit)
