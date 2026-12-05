"""Tests for the API endpoints and the background indexing helpers in app.py.

We deliberately don't use TestClient in a `with` block. That way the startup
event never fires and the real worker thread never starts - the tests call
index_document themselves instead.
"""
import hashlib
import subprocess
import threading

import pytest
from fastapi.testclient import TestClient

import app as app_module
from core.database import DocumentDatabase

from .conftest import LEAVE_POLICY


@pytest.fixture
def upload_dir(tmp_path, monkeypatch):
    folder = tmp_path / "uploads"
    folder.mkdir()
    monkeypatch.setattr(app_module, "UPLOAD_FOLDER", folder)
    return folder


@pytest.fixture
def api_db(tmp_path, monkeypatch, upload_dir) -> DocumentDatabase:
    db = DocumentDatabase(str(tmp_path / "api.db"))
    monkeypatch.setattr(app_module, "database", db)
    return db


@pytest.fixture
def client(api_db) -> TestClient:
    return TestClient(app_module.app)


@pytest.fixture
def opened(monkeypatch):
    paths = []
    monkeypatch.setattr(app_module, "open_with_default_app", paths.append)
    return paths


def upload(client, filename="leave.txt", content=LEAVE_POLICY.encode(), content_type="text/plain"):
    return client.post("/api/documents/upload", files={"file": (filename, content, content_type)})


def upload_and_index(client, **kwargs) -> int:
    job_id = upload(client, **kwargs).json()["job_id"]
    app_module.index_document(job_id)
    return client.get(f"/api/documents/status/{job_id}").json()["document_id"]


@pytest.mark.parametrize("filename, expected", [
    ("Leave Policy (v2).pdf", "Leave_Policy__v2_.pdf"),
    ("../../etc/passwd", "_.._etc_passwd"),
    ("...", "document"),
    ("résumé.docx", "r_sum_.docx"),
])
def test_sanitize_filename(filename, expected):
    assert app_module.sanitize_filename(filename) == expected


class TestUpload:
    def test_queues_job_and_stores_file(self, client, api_db, upload_dir):
        response = upload(client, filename="Leave Policy.txt")

        assert response.status_code == 202
        body = response.json()
        assert body["filename"] == "Leave_Policy.txt"
        job = api_db.get_job(body["job_id"])
        assert job["status"] == "queued"
        digest = hashlib.sha256(LEAVE_POLICY.encode()).hexdigest()
        assert (upload_dir / f"{digest[:12]}-Leave_Policy.txt").read_text() == LEAVE_POLICY

    def test_index_then_reupload_is_already_indexed(self, client, api_db):
        document_id = upload_and_index(client)

        response = upload(client)
        assert response.status_code == 200
        assert response.json()["document_id"] == document_id
        job = api_db.get_job(response.json()["job_id"])
        assert (job["status"], job["document_id"]) == ("complete", document_id)

    def test_unsupported_extension(self, client):
        response = upload(client, filename="tool.exe")
        assert response.status_code == 415
        assert response.json()["supported_extensions"] == [".docx", ".md", ".pdf", ".txt"]
        assert "'.exe'" in response.json()["error"]

    def test_missing_extension(self, client):
        assert "'unknown'" in upload(client, filename="README").json()["error"]

    def test_empty_file(self, client):
        response = upload(client, content=b"")
        assert response.status_code == 400
        assert response.json() == {"error": "The uploaded file is empty."}

    def test_file_too_large(self, client, monkeypatch):
        monkeypatch.setattr(app_module, "MAX_FILE_SIZE", 10)
        assert upload(client).status_code == 413

    def test_no_filename(self, client):
        response = upload(client, filename="")
        assert response.status_code in (400, 422)


class TestIndexDocument:
    def test_unknown_job_is_ignored(self, api_db):
        app_module.index_document("missing")

    def test_unreadable_file_marks_job_failed(self, api_db, tmp_path):
        api_db.create_indexing_job("j", "a.txt", str(tmp_path / "gone.txt"), "text/plain", 1, "h")
        app_module.index_document("j")
        job = api_db.get_job("j")
        assert job["status"] == "error"
        assert job["message"].startswith("Could not read 'a.txt'.")

    def test_empty_text_marks_job_failed(self, api_db, tmp_path):
        stored = tmp_path / "blank.txt"
        stored.write_text("")
        api_db.create_indexing_job("j", "blank.txt", str(stored), "text/plain", 1, "h")
        app_module.index_document("j")
        assert api_db.get_job("j")["error"] == "No readable text found"

    def test_already_indexed_content(self, api_db, tmp_path):
        stored = tmp_path / "a.txt"
        stored.write_text(LEAVE_POLICY)
        document_id = api_db.replace_document("a.txt", str(stored), "text/plain", 1,
                                              LEAVE_POLICY, "h", 300, 50)
        api_db.create_indexing_job("j", "a.txt", str(stored), "text/plain", 1, "h")
        app_module.index_document("j")
        job = api_db.get_job("j")
        assert (job["status"], job["document_id"]) == ("complete", document_id)
        assert job["message"] == "Document already uploaded and indexed."


class TestWorker:
    def test_reindexes_only_outdated_documents_with_existing_files(self, api_db, tmp_path):
        stored = tmp_path / "a.txt"
        stored.write_text(LEAVE_POLICY)
        api_db.replace_document("a.txt", str(stored), "text/plain", 1, "1. Old\nOld text.", "old", 300, 50)
        api_db.replace_document("gone.txt", str(tmp_path / "gone.txt"), "text/plain", 1,
                                "1. Gone\nGone text.", "x", 300, 50)
        with api_db._connect() as connection:
            connection.execute("UPDATE documents SET index_version = NULL")

        app_module.reindex_outdated_documents()

        outdated = [doc["filename"] for doc in api_db.list_outdated_documents()]
        assert outdated == ["gone.txt"]
        assert api_db.search("parental leave")[0][0]["filename"] == "a.txt"

    def test_reindex_errors_are_logged_not_raised(self, api_db, tmp_path, monkeypatch, caplog):
        stored = tmp_path / "a.txt"
        stored.write_text("text")
        api_db.replace_document("a.txt", str(stored), "text/plain", 1, "1. A\nText.", "h", 300, 50)
        with api_db._connect() as connection:
            connection.execute("UPDATE documents SET index_version = NULL")

        def boom(*args):
            raise RuntimeError("extract failed")

        monkeypatch.setattr(app_module, "extract_text", boom)
        app_module.reindex_outdated_documents()
        assert "Failed to reindex a.txt" in caplog.text

    def test_worker_processes_jobs_and_records_crashes(self, api_db, monkeypatch):
        api_db.create_indexing_job("j", "a.txt", "/nowhere", "text/plain", 1, "h")
        original_claim = api_db.claim_next_job

        def claim_once():
            job = original_claim()
            if job is None:
                monkeypatch.setattr(app_module, "worker_running", False)
            return job

        def crash(job_id):
            raise RuntimeError("worker boom")

        monkeypatch.setattr(api_db, "claim_next_job", claim_once)
        monkeypatch.setattr(app_module, "index_document", crash)
        monkeypatch.setattr(app_module.time, "sleep", lambda seconds: None)
        monkeypatch.setattr(app_module, "worker_running", True)

        app_module.indexing_worker()

        job = api_db.get_job("j")
        assert (job["status"], job["error"]) == ("error", "worker boom")

    def test_startup_and_shutdown(self, api_db, monkeypatch):
        started = []

        class FakeThread:
            def __init__(self, target, daemon, name):
                self.target, self.daemon, self.name = target, daemon, name

            def start(self):
                started.append(self)

        api_db.create_indexing_job("j", "a.txt", "/x", "text/plain", 1, "h")
        api_db.claim_next_job()
        monkeypatch.setattr(threading, "Thread", FakeThread)
        monkeypatch.setattr(app_module, "worker_running", True)

        app_module.start_indexing_worker()
        assert api_db.get_job("j")["status"] == "queued"
        assert started[0].target is app_module.indexing_worker and started[0].daemon

        app_module.stop_indexing_worker()
        assert app_module.worker_running is False


class TestDocumentsApi:
    def test_status_not_found(self, client):
        response = client.get("/api/documents/status/nope")
        assert response.status_code == 404

    def test_list_and_delete(self, client, api_db):
        document_id = upload_and_index(client)
        stored = api_db.get_document(document_id)["stored_path"]

        documents = client.get("/api/documents").json()["documents"]
        assert [doc["filename"] for doc in documents] == ["leave.txt"]

        response = client.delete(f"/api/documents/{document_id}")
        assert response.json() == {"message": "leave.txt deleted successfully."}
        assert not __import__("pathlib").Path(stored).exists()
        assert client.get("/api/documents").json() == {"documents": []}
        assert client.delete(f"/api/documents/{document_id}").status_code == 404

    def test_delete_when_file_already_gone(self, client, api_db):
        document_id = upload_and_index(client)
        __import__("os").remove(api_db.get_document(document_id)["stored_path"])
        assert client.delete(f"/api/documents/{document_id}").status_code == 200


class TestSearchApi:
    def test_requires_query(self, client):
        assert client.get("/api/documents/search", params={"q": "  "}).status_code == 400

    def test_returns_results(self, client):
        upload_and_index(client)
        results = client.get("/api/documents/search", params={"q": "How many days of sick leave?"}).json()["results"]
        assert results[0]["section_title"] == "Sick leave"
        assert results[0]["highlight"] == "up to five days"

    def test_not_found_message(self, client):
        upload_and_index(client)
        body = client.get("/api/documents/search", params={"q": "pension"}).json()
        assert body == {
            "results": [],
            "missing_terms": ["pension"],
            "message": app_module.NOT_FOUND_MESSAGE,
        }

    def test_search_error_returns_400(self, client, api_db, monkeypatch):
        def broken(query, limit):
            raise RuntimeError("bad fts")

        monkeypatch.setattr(api_db, "search", broken)
        response = client.get("/api/documents/search", params={"q": "leave"})
        assert response.status_code == 400
        assert response.json() == {"error": "The search query could not be parsed."}


class TestOpenDocument:
    def test_opens_stored_file(self, client, api_db, opened, upload_dir):
        document_id = upload_and_index(client)
        response = client.post(f"/api/documents/{document_id}/open")
        assert response.json() == {"message": "Opening leave.txt..."}
        assert opened[0].parent == upload_dir.resolve()

    def test_falls_back_to_filename_for_stale_id(self, client, opened):
        upload_and_index(client)
        response = client.post("/api/documents/999/open", params={"filename": "leave.txt"})
        assert response.status_code == 200
        assert len(opened) == 1

    def test_unknown_document(self, client, opened):
        response = client.post("/api/documents/999/open", params={"filename": "x.txt"})
        assert response.status_code == 404
        assert response.json()["error"].startswith("x.txt no longer exists.")
        response = client.post("/api/documents/999/open")
        assert response.json()["error"].startswith("This document no longer exists.")
        assert opened == []

    def test_refuses_files_outside_upload_folder(self, client, api_db, opened, tmp_path):
        outside = tmp_path / "secret.txt"
        outside.write_text(LEAVE_POLICY)
        document_id = api_db.replace_document("secret.txt", str(outside), "text/plain", 1,
                                              LEAVE_POLICY, "h", 300, 50)
        assert client.post(f"/api/documents/{document_id}/open").status_code == 403
        assert opened == []

    def test_relative_path_resolved_from_backend_dir(self, client, api_db, opened, monkeypatch, tmp_path):
        monkeypatch.setattr(app_module, "BACKEND_DIR", tmp_path)
        document_id = api_db.replace_document("rel.txt", "uploads/rel.txt", "text/plain", 1,
                                              LEAVE_POLICY, "h", 300, 50)
        response = client.post(f"/api/documents/{document_id}/open")
        assert response.status_code == 404
        assert response.json()["error"] == "The file for rel.txt is missing. Upload it again to open it."

    def test_os_error_returns_500(self, client, monkeypatch):
        document_id = upload_and_index(client)

        def fail(path):
            raise OSError("no default app")

        monkeypatch.setattr(app_module, "open_with_default_app", fail)
        response = client.post(f"/api/documents/{document_id}/open")
        assert response.status_code == 500
        assert "no default app" in response.json()["error"]


class TestOpenWithDefaultApp:
    @pytest.mark.parametrize("platform, command", [("darwin", "open"), ("linux", "xdg-open")])
    def test_popen_platforms(self, monkeypatch, tmp_path, platform, command):
        calls = []
        monkeypatch.setattr(app_module.sys, "platform", platform)
        monkeypatch.setattr(subprocess, "Popen", calls.append)
        app_module.open_with_default_app(tmp_path / "a.txt")
        assert calls == [[command, str(tmp_path / "a.txt")]]

    def test_windows(self, monkeypatch, tmp_path):
        calls = []
        monkeypatch.setattr(app_module.sys, "platform", "win32")
        monkeypatch.setattr(app_module.os, "startfile", calls.append, raising=False)
        app_module.open_with_default_app(tmp_path / "a.txt")
        assert calls == [str(tmp_path / "a.txt")]
