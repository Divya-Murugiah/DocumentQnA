"""The local backend (PLATFORM=local) - SQLite, keyword search and extractive answers.

Don't start this file directly. Go through main.py, which looks at PLATFORM and
loads either this app or the Azure one (azure_infra/api.py).
"""
import asyncio
import hashlib
import logging
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from core.common import NOT_FOUND_MESSAGE, error_response, sanitize_filename  # noqa: F401
from core.config import BACKEND_DIR, settings
from core.database import DocumentDatabase
from indexing.extraction import ALLOWED_EXTENSIONS, extension_for, extract_text


logging.basicConfig(
    level=logging.DEBUG if settings.debug else logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
LOGGER = logging.getLogger("document-qna.app")

MAX_FILE_SIZE = settings.max_file_size
UPLOAD_FOLDER = settings.upload_dir
DATABASE_PATH = settings.database_path

app = FastAPI(title="Document QnA API", debug=settings.debug)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.frontend_origin],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

UPLOAD_FOLDER.mkdir(parents=True, exist_ok=True)
DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
database = DocumentDatabase(str(DATABASE_PATH))
worker_thread: Optional[threading.Thread] = None
worker_running = True


@app.get("/api/config")
async def client_config():
    """Lets the frontend know it's talking to the local backend. There's no sign-in locally."""
    return {"platform": "local", "auth": {"enabled": False}}


def index_document(job_id: str):
    """Runs one queued upload through extract -> chunk -> save, updating the job as it
    goes so the frontend's progress bar has something to show. Failures are written
    to the job rather than raised, because nobody is waiting on this call directly."""
    job = database.get_job(job_id)
    if not job:
        return

    original_filename = job["filename"]
    stored_path = Path(job["stored_path"])
    mime_type = job["mime_type"]
    content_hash = job["content_hash"]

    database.update_job(job_id, "extracting", 25, "Extracting document text...")

    try:
        file_bytes = stored_path.read_bytes()
        content = extract_text(original_filename, file_bytes)
        LOGGER.debug("Parsed document %s: %d characters", original_filename, len(content))
    except (OSError, UnicodeDecodeError, ValueError, RuntimeError) as error:
        database.update_job(job_id, "error", 0, f"Could not read '{original_filename}'. {str(error)}", error=str(error))
        return

    if not content:
        database.update_job(job_id, "error", 0, "No readable text was found in the document.", error="No readable text found")
        return

    # Checked again here (the upload route already did it) because two uploads of the
    # same file can both be queued before the first one finishes indexing.
    existing = database.find_document_by_hash(original_filename, content_hash)
    if existing:
        database.update_job(job_id, "complete", 100, "Document already uploaded and indexed.", document_id=existing["id"])
        return

    database.update_job(job_id, "indexing", 70, "Replacing or indexing document text...")

    LOGGER.debug("Persisting document %s with content hash %s", original_filename, content_hash)
    document_id = database.replace_document(
        filename=original_filename,
        stored_path=str(stored_path),
        mime_type=mime_type,
        size_bytes=len(file_bytes),
        content=content,
        content_hash=content_hash,
        chunk_size=settings.chunk_size,
        chunk_overlap=settings.chunk_overlap,
    )

    database.update_job(job_id, "complete", 100, "Document uploaded and indexed successfully.", document_id=document_id)


def indexing_worker():
    # The startup re-index runs on this same thread, so it can't clash with an
    # upload writing to the database at the same time. Uploads just wait their turn.
    reindex_outdated_documents()
    while worker_running:
        job = database.claim_next_job()
        if not job:
            time.sleep(0.5)
            continue
        try:
            index_document(job["id"])
        except Exception as error:
            # Catch everything so one bad file can't kill the worker thread for good.
            database.update_job(job["id"], "error", 0, "Indexing worker failed.", error=str(error))


def reindex_outdated_documents():
    """Re-chunks any documents that were indexed with an older INDEX_VERSION. Their ids stay the same."""
    for document in database.list_outdated_documents():
        stored_path = Path(document["stored_path"])
        if not stored_path.exists():
            continue

        try:
            file_bytes = stored_path.read_bytes()
            content_hash = hashlib.sha256(file_bytes).hexdigest()
            content = extract_text(document["filename"], file_bytes)
            database.replace_document(
                filename=document["filename"],
                stored_path=str(stored_path),
                mime_type=document["mime_type"],
                size_bytes=len(file_bytes),
                content=content,
                content_hash=content_hash,
                chunk_size=settings.chunk_size,
                chunk_overlap=settings.chunk_overlap,
                force=True,
            )
            LOGGER.info("Reindexed existing document %s", document["filename"])
        except Exception as error:
            LOGGER.exception("Failed to reindex %s: %s", document["filename"], error)


@app.on_event("startup")
def start_indexing_worker():
    global worker_thread
    # Anything left "processing" was cut off by a crash or restart, so queue it again.
    database.recover_jobs()
    worker_thread = threading.Thread(target=indexing_worker, daemon=True, name="document-indexing-worker")
    worker_thread.start()


@app.on_event("shutdown")
def stop_indexing_worker():
    global worker_running
    worker_running = False


@app.post("/api/documents/upload")
async def upload_document(file: UploadFile = File(...)):
    """Saves the file and queues it for the worker, then returns straight away.

    202 means "queued, poll the status endpoint". 200 means we already had this
    exact file (same name and hash), so there's nothing to index. The database
    calls go through asyncio.to_thread because sqlite3 blocks, and we don't want
    to hold up other requests while it waits.
    """
    if not file.filename:
        return error_response("No file was provided.", 400)

    original_filename = sanitize_filename(file.filename)
    extension = extension_for(original_filename)

    if extension not in ALLOWED_EXTENSIONS:
        return error_response(
            f"'{extension or 'unknown'}' files are not supported. Upload PDF, DOCX, TXT, or Markdown files.",
            415,
            supported_extensions=sorted(ALLOWED_EXTENSIONS),
        )

    file_bytes = await file.read()

    if not file_bytes:
        return error_response("The uploaded file is empty.", 400)
    if len(file_bytes) > MAX_FILE_SIZE:
        return error_response("The uploaded file exceeds the 25 MB limit.", 413)

    content_hash = hashlib.sha256(file_bytes).hexdigest()
    # The hash prefix keeps two versions of the same file from overwriting each other
    # on disk while the new one is still being indexed.
    stored_path = UPLOAD_FOLDER / f"{content_hash[:12]}-{original_filename}"
    await asyncio.to_thread(stored_path.write_bytes, file_bytes)

    existing = await asyncio.to_thread(
        database.find_document_by_hash,
        original_filename,
        content_hash,
    )
    if existing:
        # Still create a (finished) job, so the frontend can treat both cases the same way.
        job_id = str(uuid.uuid4())
        await asyncio.to_thread(
            database.create_indexing_job,
            job_id,
            original_filename,
            str(stored_path),
            file.content_type,
            len(file_bytes),
            content_hash,
        )
        await asyncio.to_thread(
            database.update_job,
            job_id,
            "complete",
            100,
            "Document already uploaded and indexed.",
            existing["id"],
        )
        return JSONResponse(status_code=200, content={
            "job_id": job_id,
            "filename": original_filename,
            "message": "Document already uploaded and indexed.",
            "document_id": existing["id"],
        })

    job_id = str(uuid.uuid4())
    await asyncio.to_thread(
        database.create_indexing_job,
        job_id,
        original_filename,
        str(stored_path),
        file.content_type,
        len(file_bytes),
        content_hash,
    )

    return JSONResponse(
        status_code=202,
        content={
            "job_id": job_id,
            "filename": original_filename,
            "message": "Document upload started.",
        },
    )


@app.get("/api/documents/status/{job_id}")
async def indexing_status(job_id: str):
    job = await asyncio.to_thread(database.get_job, job_id)
    if not job:
        return error_response("Indexing job not found.", 404)
    return job


@app.get("/api/documents")
async def list_documents():
    documents = await asyncio.to_thread(database.list_documents)
    return {"documents": documents}


def open_with_default_app(path: Path) -> None:
    """Opens a file with whatever app the OS would use if you double-clicked it
    (Word, Preview, a text editor and so on). Note sys.platform is "darwin" on
    macOS and "win32" on Windows."""
    if sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    elif sys.platform.startswith("win"):
        os.startfile(str(path))  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", str(path)])


@app.post("/api/documents/{document_id}/open")
async def open_document(document_id: int, filename: str = ""):
    """Opens a stored document on this machine (this only makes sense because the
    backend runs locally).

    Citations in the chat history hold on to the document id they were created
    with. If someone deleted the document and uploaded it again, it now has a
    different id, so in that case we look it up by filename instead. We never
    open anything outside the upload folder.
    """
    document = await asyncio.to_thread(database.get_document, document_id)
    if not document and filename:
        document = await asyncio.to_thread(database.find_document_by_filename, filename)
    if not document:
        name = filename or "This document"
        return error_response(
            f"{name} no longer exists. It may have been deleted. Upload it again to open it.",
            404,
        )

    stored_path = Path(document["stored_path"])
    if not stored_path.is_absolute():
        stored_path = BACKEND_DIR / stored_path
    stored_path = stored_path.resolve()

    if not stored_path.is_relative_to(UPLOAD_FOLDER.resolve()):
        return error_response("This document cannot be opened.", 403)
    if not await asyncio.to_thread(stored_path.exists):
        return error_response(
            f"The file for {document['filename']} is missing. Upload it again to open it.",
            404,
        )

    try:
        await asyncio.to_thread(open_with_default_app, stored_path)
    except OSError as error:
        LOGGER.exception("Could not open %s", stored_path)
        return error_response(f"Could not open {document['filename']}: {error}", 500)

    return {"message": f"Opening {document['filename']}..."}


@app.delete("/api/documents/{document_id}")
async def delete_document(document_id: int):
    deleted = await asyncio.to_thread(database.delete_document, document_id)
    if not deleted:
        return error_response("Document not found.", 404)

    stored_path = Path(deleted["stored_path"])
    if await asyncio.to_thread(stored_path.exists):
        await asyncio.to_thread(stored_path.unlink)

    return {"message": f"{deleted['filename']} deleted successfully."}


@app.get("/api/documents/search")
async def search_documents(q: str = ""):
    """Answers a question with passages from the documents. The scoring and the
    "not found" rules are explained in retrieval/search.py."""
    query = q.strip()

    if not query:
        return error_response(
            "Provide a search query with the 'q' parameter.",
            400,
        )

    try:
        matches, missing_terms = await asyncio.to_thread(database.search, query, settings.top_k)
    except Exception:
        LOGGER.exception("Search failed for %r", query)
        return error_response("The search query could not be parsed.", 400)

    if missing_terms or not matches:
        # missing_terms stays in the response because it's handy for debugging, but
        # the user just gets asked to rephrase - we don't tell them which word was missing.
        return {
            "results": [],
            "missing_terms": missing_terms,
            "message": NOT_FOUND_MESSAGE,
        }

    return {"results": matches}
