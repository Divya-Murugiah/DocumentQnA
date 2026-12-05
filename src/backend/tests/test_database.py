"""Tests DocumentDatabase through its public API - storage, jobs and search."""
import json
import sqlite3

import pytest

from core import database as database_module
from core.database import DocumentDatabase

from .conftest import LEAVE_POLICY, SECURITY_POLICY


def _columns(db_path, table):
    with sqlite3.connect(db_path) as connection:
        return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


class TestSchema:
    def test_creates_tables_and_parent_directory(self, tmp_path):
        db_path = tmp_path / "nested" / "dir" / "docs.db"
        DocumentDatabase(str(db_path))
        with sqlite3.connect(db_path) as connection:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
        assert {"documents", "indexing_jobs", "sections", "chunks", "chunks_fts"} <= tables

    def test_migrates_old_schema(self, tmp_path):
        db_path = tmp_path / "old.db"
        with sqlite3.connect(db_path) as connection:
            connection.executescript(
                """
                CREATE TABLE documents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, filename TEXT NOT NULL,
                    stored_path TEXT NOT NULL, mime_type TEXT, size_bytes INTEGER NOT NULL,
                    uploaded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
                CREATE TABLE sections (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, document_id INTEGER NOT NULL,
                    section_index INTEGER NOT NULL, section_number TEXT, title TEXT,
                    page_number INTEGER NOT NULL DEFAULT 1, content TEXT NOT NULL);
                CREATE TABLE chunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, document_id INTEGER NOT NULL,
                    chunk_index INTEGER NOT NULL, content TEXT NOT NULL);
                CREATE VIRTUAL TABLE chunks_fts USING fts5(chunk_id UNINDEXED, document_id UNINDEXED, content);
                INSERT INTO documents (filename, stored_path, size_bytes) VALUES ('a.txt', 'a', 1);
                INSERT INTO chunks (document_id, chunk_index, content) VALUES (1, 0, 'Employees travelling abroad');
                """
            )

        db = DocumentDatabase(str(db_path))

        assert {"content_hash", "metadata", "index_version"} <= _columns(db_path, "documents")
        assert "part_title" in _columns(db_path, "sections")
        assert {"section_number", "section_title", "subsection_title", "page_number", "section_id"} <= (
            _columns(db_path, "chunks")
        )
        with sqlite3.connect(db_path) as connection:
            fts_sql = connection.execute(
                "SELECT sql FROM sqlite_master WHERE name = 'chunks_fts'"
            ).fetchone()[0]
            # Thanks to Porter stemming, "travel" now matches "travelling" in the stored text.
            hits = connection.execute(
                "SELECT chunk_id FROM chunks_fts WHERE chunks_fts MATCH 'travel'"
            ).fetchall()
        assert "porter" in fts_sql
        assert hits == [("1",)]
        # The out-of-date document should show up as needing a re-index.
        assert [doc["filename"] for doc in db.list_outdated_documents()] == ["a.txt"]


class TestReplaceDocument:
    def test_indexes_sections_chunks_and_metadata(self, db, add_document):
        document_id = add_document("leave.txt", LEAVE_POLICY)

        documents = db.list_documents()
        assert len(documents) == 1
        assert documents[0]["id"] == document_id
        assert documents[0]["chunk_count"] == 3
        with db._connect() as connection:
            row = connection.execute("SELECT metadata, index_version FROM documents").fetchone()
            titles = [r[0] for r in connection.execute("SELECT title FROM sections ORDER BY section_index")]
        assert json.loads(row["metadata"])["title"] == "Leave Policy"
        assert row["index_version"] == database_module.INDEX_VERSION
        assert titles == ["Annual leave", "Sick leave", "Parental leave"]
        assert db.list_outdated_documents() == []

    def test_same_content_is_not_reindexed(self, db, add_document):
        first = add_document("leave.txt", LEAVE_POLICY, content_hash="same")
        second = add_document("leave.txt", LEAVE_POLICY, content_hash="same")
        assert first == second
        assert db.list_documents()[0]["chunk_count"] == 3

    def test_force_reindexes_same_content(self, db, add_document):
        first = add_document("leave.txt", LEAVE_POLICY, content_hash="same")
        second = add_document("leave.txt", LEAVE_POLICY, content_hash="same", force=True)
        assert first == second
        assert db.list_documents()[0]["chunk_count"] == 3

    def test_new_version_keeps_id_and_removes_old_file(self, db, tmp_path):
        old_file = tmp_path / "old-leave.txt"
        old_file.write_text("old")
        new_file = tmp_path / "new-leave.txt"
        new_file.write_text("new")

        common = dict(filename="leave.txt", mime_type="text/plain", size_bytes=3,
                      chunk_size=300, chunk_overlap=50)
        first = db.replace_document(stored_path=str(old_file), content=LEAVE_POLICY,
                                    content_hash="v1", **common)
        second = db.replace_document(stored_path=str(new_file), content=SECURITY_POLICY,
                                     content_hash="v2", **common)

        assert first == second
        assert not old_file.exists()
        assert new_file.exists()
        assert db.list_documents()[0]["chunk_count"] == 2
        assert db.find_document_by_hash("leave.txt", "v2")["id"] == first
        assert db.find_document_by_hash("leave.txt", "v1") is None

    def test_older_duplicate_rows_are_removed(self, db, add_document):
        with db._connect() as connection:
            for stored in ("", "missing-path"):
                connection.execute(
                    "INSERT INTO documents (filename, stored_path, size_bytes) VALUES ('leave.txt', ?, 1)",
                    (stored,),
                )
        document_id = add_document("leave.txt", LEAVE_POLICY)
        assert [doc["id"] for doc in db.list_documents()] == [document_id]


class TestDocumentLookups:
    def test_get_find_and_delete(self, db, add_document):
        document_id = add_document("leave.txt", LEAVE_POLICY)

        assert db.get_document(document_id)["filename"] == "leave.txt"
        assert db.find_document_by_filename("leave.txt")["id"] == document_id
        assert db.get_document(999) is None
        assert db.find_document_by_filename("nope.txt") is None

        deleted = db.delete_document(document_id)
        assert deleted["id"] == document_id
        assert db.list_documents() == []
        assert db.search("annual leave") == ([], ["annual", "leave"])
        assert db.delete_document(document_id) is None


class TestJobs:
    def test_job_lifecycle(self, db):
        assert db.claim_next_job() is None
        db.create_indexing_job("job-1", "a.txt", "/tmp/a.txt", "text/plain", 10, "hash")

        job = db.get_job("job-1")
        assert (job["status"], job["progress"]) == ("queued", 10)

        claimed = db.claim_next_job()
        assert claimed["id"] == "job-1"
        assert db.get_job("job-1")["status"] == "processing"
        assert db.claim_next_job() is None

        db.recover_jobs()
        assert db.get_job("job-1")["status"] == "queued"

        db.update_job("job-1", "error", 0, "Failed", error="boom")
        job = db.get_job("job-1")
        assert (job["status"], job["message"], job["error"]) == ("error", "Failed", "boom")

        db.update_job("job-1", "complete", 100, "Done", document_id=7)
        assert db.get_job("job-1")["document_id"] == 7
        assert db.get_job("missing") is None


class TestSearch:
    @pytest.fixture
    def indexed(self, add_document):
        return {
            "leave": add_document("leave.txt", LEAVE_POLICY),
            "security": add_document("security.txt", SECURITY_POLICY),
        }

    def test_finds_the_right_section(self, db, indexed):
        results, missing = db.search("When must annual leave requests be submitted?")
        assert missing == []
        assert results[0]["section_title"] == "Annual leave"
        assert results[0]["document_id"] == indexed["leave"]
        assert "two weeks in advance" in results[0]["excerpt"]
        assert results[0]["highlight"] is None

    def test_quantity_question_highlights_figure(self, db, indexed):
        results, _ = db.search("How many days of sick leave?")
        assert results[0]["section_title"] == "Sick leave"
        assert results[0]["highlight"] == "up to five days"
        assert all(result["highlight"] for result in results)

    def test_reports_words_missing_from_every_document(self, db, indexed):
        assert db.search("What is the pension scheme?") == ([], ["pension", "scheme"])

    def test_one_unknown_word_rejects_the_whole_question(self, db, indexed):
        assert db.search("Who approves annual leave?") == ([], ["approves"])

    def test_corrects_typos(self, db, indexed):
        results, missing = db.search("passwrds characters")
        assert missing == []
        assert results[0]["section_title"] == "Passwords"

    def test_ignores_misspelt_question_words(self, db, indexed):
        results, missing = db.search("Howw manyy days sick leave?")
        assert missing == []
        assert results[0]["section_title"] == "Sick leave"

    def test_only_stop_words(self, db, indexed):
        assert db.search("What is it?") == ([], [])

    def test_requires_half_the_terms_in_one_section(self, db, indexed):
        # All the words are in the index, but no single section has two of the three.
        assert db.search("encryption parental passwords") == ([], [])

    def test_limit(self, db, indexed):
        results, _ = db.search("leave", limit=1)
        assert len(results) == 1

    def test_matches_from_other_documents_are_included(self, db, add_document):
        add_document("a.txt", "1. Remote work\nStaff may work remotely on Fridays.")
        add_document("b.txt", "1. Remote access\nStaff must use the VPN when remotely connected.")
        results, _ = db.search("remotely staff")
        assert {result["filename"] for result in results} == {"a.txt", "b.txt"}

    def test_chunk_without_section_is_searchable(self, db):
        with db._connect() as connection:
            connection.execute(
                "INSERT INTO documents (id, filename, stored_path, size_bytes, metadata) "
                "VALUES (1, 'raw.txt', 'raw', 1, 'not json')"
            )
            connection.execute(
                "INSERT INTO chunks (id, document_id, chunk_index, content, page_number) "
                "VALUES (1, 1, 0, 'Visitors must sign in at reception.', 2)"
            )
            connection.execute(
                "INSERT INTO chunks_fts (chunk_id, document_id, content) "
                "VALUES ('1', '1', 'Visitors must sign in at reception.')"
            )
        results, _ = db.search("visitors reception")
        assert results[0]["excerpt"] == "Visitors must sign in at reception."
        assert results[0]["page_number"] == 2
