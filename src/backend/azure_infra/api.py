"""The Azure backend (PLATFORM=azure). Same API as app.py, but chat history is kept on the server too.

Start it with `uvicorn main:app` and PLATFORM=azure. Resource names are read from
the app settings, and every call to Azure signs in with managed identity (see clients.py).
"""
import asyncio
import logging
import os
import re
import threading
import uuid
from typing import Optional

from fastapi import Body, Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from azure_infra import indexing, search_index, store
from azure_infra.answer import answer_question
from azure_infra.auth import current_user
from azure_infra.clients import AzureClients, build_clients, credential
from azure_infra.extraction import ALLOWED_EXTENSIONS
from core.common import error_response, sanitize_filename
from core.config import settings
from indexing.extraction import extension_for

logging.basicConfig(
    level=logging.DEBUG if settings.debug else logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
LOGGER = logging.getLogger("document-qna.azure.api")


def configure_telemetry() -> None:  # pragma: no cover - can't test without Application Insights
    """Sends requests, dependencies (the Azure SDK calls) and logs to Application
    Insights. It signs in with the managed identity because local auth is turned off."""
    if not os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING"):
        return
    from azure.monitor.opentelemetry import configure_azure_monitor

    configure_azure_monitor(credential=credential(), logger_name="document-qna")


configure_telemetry()

# Cosmos ids can't contain / \ ? or #. Job and conversation ids are UUIDs anyway.
SAFE_ID = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")

app = FastAPI(title="Document QnA API (Azure)", debug=settings.debug)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[origin.strip() for origin in settings.frontend_origin.split(",") if origin.strip()],
    allow_credentials=False,  # we use bearer tokens, not cookies
    allow_methods=["*"],
    allow_headers=["*"],
)

_state: dict = {"clients": None, "worker": None, "stop": threading.Event()}


@app.exception_handler(StarletteHTTPException)
async def http_error(_request, error: StarletteHTTPException):
    # Use the same {"error": ...} shape as all the other errors so the frontend can show it.
    return error_response(str(error.detail), error.status_code)


def get_clients() -> AzureClients:
    # FastAPI dependency. Startup builds the clients, so a request that sneaks in
    # before that's done gets a clear 503 instead of a crash.
    clients = _state["clients"]
    if clients is None:
        raise HTTPException(status_code=503, detail="The Azure backend is still starting.")
    return clients


@app.on_event("startup")
def startup() -> None:
    # Make sure the search index exists, queue anything indexed by an older
    # AZURE_INDEX_VERSION, then start the queue worker.
    clients = build_clients(settings)  # blows up straight away if an app setting is missing
    search_index.ensure_index(clients.search_indexes, settings)
    _state["clients"] = clients
    try:
        queued = indexing.queue_outdated_documents(clients, lambda: str(uuid.uuid4()))
        if queued:
            LOGGER.info("Queued %d documents for re-indexing", queued)
    except Exception:
        LOGGER.exception("Could not check for outdated documents")
    start_worker(clients)


def start_worker(clients: AzureClients) -> None:
    _state["stop"].clear()
    worker = threading.Thread(target=indexing.run_worker, args=(clients, settings, _state["stop"]),
                              daemon=True, name="azure-indexing-worker")
    _state["worker"] = worker
    worker.start()


@app.on_event("shutdown")
def shutdown() -> None:
    _state["stop"].set()


# --- config ---
@app.get("/api/config")
def client_config():
    """No sign-in needed for this one. Tells the frontend it's on the Azure backend and how to sign in."""
    auth = {"enabled": settings.auth_required}
    if settings.auth_required:
        auth.update(tenantId=settings.auth_tenant_id, clientId=settings.auth_spa_client_id,
                    scope=settings.api_scope)
    return {"platform": "azure", "auth": auth}


@app.get("/healthz")
def health():
    # App Service health check. No sign-in needed.
    return {"status": "ok" if _state["clients"] is not None else "starting"}


# --- documents ---
@app.post("/api/documents/upload")
async def upload_document(file: UploadFile = File(...), _user: str = Depends(current_user),
                          clients: AzureClients = Depends(get_clients)):
    if not file.filename:
        return error_response("No file was provided.", 400)

    filename = sanitize_filename(file.filename)
    extension = extension_for(filename)
    if extension not in ALLOWED_EXTENSIONS:
        return error_response(
            f"'{extension or 'unknown'}' files are not supported. Upload PDF, DOCX, TXT, or Markdown files.",
            415, supported_extensions=sorted(ALLOWED_EXTENSIONS),
        )

    file_bytes = await file.read()
    if not file_bytes:
        return error_response("The uploaded file is empty.", 400)
    if len(file_bytes) > settings.max_file_size:
        return error_response("The uploaded file exceeds the 25 MB limit.", 413)

    outcome = await asyncio.to_thread(indexing.start_upload, clients, str(uuid.uuid4()),
                                      filename, file_bytes, file.content_type)
    return JSONResponse(status_code=outcome["status_code"], content=outcome["body"])


@app.get("/api/documents/status/{job_id}")
def indexing_status(job_id: str, _user: str = Depends(current_user),
                    clients: AzureClients = Depends(get_clients)):
    job = store.read(clients.cosmos_jobs, job_id, job_id) if SAFE_ID.match(job_id) else None
    if not job:
        return error_response("Indexing job not found.", 404)
    return job


@app.get("/api/documents")
def list_documents(_user: str = Depends(current_user), clients: AzureClients = Depends(get_clients)):
    documents = store.list_documents(clients.cosmos_documents)
    return {"documents": [
        {key: document.get(key) for key in
         ("id", "filename", "mime_type", "size_bytes", "uploaded_at", "chunk_count", "image_count")}
        for document in documents
    ]}


@app.post("/api/documents/{document_id}/open")
def open_document(document_id: str, filename: str = "", _user: str = Depends(current_user),
                  clients: AzureClients = Depends(get_clients)):
    """Returns a read-only link that expires soon. The browser opens it in a new tab.

    Citations in the chat history hold on to the id they were created with. If the
    document has since been deleted and uploaded again, we find it by filename instead.
    """
    document = store.read(clients.cosmos_documents, document_id, document_id)
    if not document and filename:
        document = store.find_document_by_filename(clients.cosmos_documents, filename)
    if not document:
        name = filename or "This document"
        return error_response(f"{name} no longer exists. It may have been deleted. Upload it again to open it.", 404)

    url = store.read_only_url(clients.blob_service, settings.azure_storage_documents_container,
                              document["blob_name"], document["filename"])
    return {"message": f"Opening {document['filename']}...", "url": url}


@app.delete("/api/documents/{document_id}")
def delete_document(document_id: str, _user: str = Depends(current_user),
                    clients: AzureClients = Depends(get_clients)):
    deleted = indexing.delete_document(clients, document_id)
    if not deleted:
        return error_response("Document not found.", 404)
    return {"message": f"{deleted['filename']} deleted successfully."}


@app.get("/api/documents/search")
def search_documents(q: str = "", conversation_id: Optional[str] = None,
                     user: str = Depends(current_user), clients: AzureClients = Depends(get_clients)):
    query = q.strip()
    if not query:
        return error_response("Provide a search query with the 'q' parameter.", 400)

    conversation = None
    if conversation_id and SAFE_ID.match(conversation_id):
        conversation = store.get_conversation(clients.cosmos_conversations, user, conversation_id)
    try:
        return answer_question(clients, settings, query, conversation)
    except Exception:
        LOGGER.exception("Answering failed for %r", query)
        return error_response("Something went wrong while searching your documents. Please try again.", 502)


# --- chat history ---
@app.get("/api/conversations")
def list_conversations(user: str = Depends(current_user), clients: AzureClients = Depends(get_clients)):
    return {"conversations": store.list_conversations(clients.cosmos_conversations, user)}


@app.put("/api/conversations/{conversation_id}")
def save_conversation(conversation_id: str, conversation: dict = Body(...),
                      user: str = Depends(current_user), clients: AzureClients = Depends(get_clients)):
    # Only copy the fields we know about, so the browser can't write anything else
    # (like a different userId) into the record.
    if not SAFE_ID.match(conversation_id) or not isinstance(conversation.get("messages"), list):
        return error_response("Invalid conversation.", 400)
    store.save_conversation(clients.cosmos_conversations, user, {
        "id": conversation_id,
        "title": str(conversation.get("title") or "New chat")[:200],
        "createdAt": conversation.get("createdAt"),
        "updatedAt": conversation.get("updatedAt"),
        "messages": conversation["messages"],
    })
    return {"id": conversation_id}


@app.delete("/api/conversations/{conversation_id}")
def delete_conversation(conversation_id: str, user: str = Depends(current_user),
                        clients: AzureClients = Depends(get_clients)):
    if not SAFE_ID.match(conversation_id):
        return error_response("Invalid conversation.", 400)
    store.delete(clients.cosmos_conversations, conversation_id, user)
    return {"id": conversation_id}

