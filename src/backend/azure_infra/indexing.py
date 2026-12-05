"""The Azure indexing pipeline and the worker that reads the queue.

When a file is uploaded, we save it to Blob, save a job in Cosmos and put the job
id on the Storage Queue. The worker then picks it up and runs it through Document
Intelligence, describes the images, splits it into section chunks
(indexing/chunking.py), creates embeddings, pushes it to AI Search and finally
writes the document record.

Using a queue means several App Service instances can share the work. While one
worker is busy with a message, nobody else can see it, and if that worker dies
the message reappears for someone else to pick up.
"""
import hashlib
import json
import logging
import threading
from typing import Any, Optional

from azure_infra import search_index, store
from azure_infra.clients import AzureClients
from azure_infra.extraction import FIGURE_LINE, ExtractedDocument, extract_document
from azure_infra.models import describe_image, embed_texts
from core.config import Settings
from indexing.chunking import chunk_paragraphs, parse_metadata, split_into_sections

LOGGER = logging.getLogger("document-qna.azure.indexing")

# Bump this whenever the Azure extraction or chunking output changes. Older documents
# get re-indexed once when the app starts. This is separate from the local INDEX_VERSION.
AZURE_INDEX_VERSION = 1

MAX_SECTION_CONTENT = 12000  # characters of section text stored with each chunk
# How long a message stays hidden from other workers while one works on it. It has to
# be longer than the slowest document takes, or it would get processed twice.
VISIBILITY_TIMEOUT_SECONDS = 15 * 60
MAX_ATTEMPTS = 3
IDLE_WAIT_SECONDS = 2.0


def document_id_for(filename: str) -> str:
    """Gives each filename a fixed id, so uploading the same file again replaces it (same as local mode)."""
    return hashlib.sha256(filename.encode("utf-8")).hexdigest()[:24]


def blob_name_for(document_id: str, content_hash: str, filename: str) -> str:
    return f"{document_id}/{content_hash[:12]}-{filename}"


# --- chunks ---
def _section_label(section: dict) -> str:
    title = section["title"] or ""
    return f"{section['number']}. {title}" if section["number"] else title


def build_chunks(document_id: str, filename: str, extracted: ExtractedDocument,
                 chunk_size: int, chunk_overlap: int) -> list:
    """Builds the search documents (no vectors yet) for each text chunk and each described image."""
    chunks: list = []
    for section_index, section in enumerate(split_into_sections(extracted.content)):
        paragraphs = []
        figures = []
        for page, text in section["paragraphs"]:
            marker = FIGURE_LINE.match(text)
            if marker:
                figure = extracted.figures.get(marker.group(1))
                if figure is not None and figure.description:
                    figures.append(figure)
            else:
                paragraphs.append((page, text))

        figure_texts = [f"Image on page {figure.page}: {figure.description}" for figure in figures]
        section_content = "\n".join([text for _, text in paragraphs] + figure_texts)
        base = {
            "document_id": document_id,
            "filename": filename,
            "section_index": section_index,
            "section_number": section["number"],
            "section_title": section["title"],
            "part_title": section["part"],
            "section_content": section_content[:MAX_SECTION_CONTENT],
        }

        for page, text in chunk_paragraphs(paragraphs, chunk_size, chunk_overlap):
            chunks.append({**base, "content_type": "text", "content": text,
                           "page_number": page, "image_blob": None})
        for figure in figures:
            content = f"{figure.caption}\n{figure.description}" if figure.caption else figure.description
            chunks.append({**base, "content_type": "image", "content": content,
                           "page_number": figure.page, "image_blob": figure.blob_name or None})

    for index, chunk in enumerate(chunks):
        chunk["id"] = f"{document_id}-{index}"
        chunk["chunk_index"] = index
    return chunks


def embedding_text(chunk: dict) -> str:
    # Include the heading with the text so "study leave" finds the "Study leave" section.
    return "\n".join(part for part in (chunk["part_title"], chunk["section_title"], chunk["content"]) if part)


# --- uploads ---
def queue_job(clients: AzureClients, job: dict) -> dict:
    created = store.create_job(clients.cosmos_jobs, job)
    clients.queue.send_message(json.dumps({"job_id": job["id"]}))
    return created


def start_upload(clients: AzureClients, job_id: str, filename: str, file_bytes: bytes,
                 content_type: Optional[str]) -> dict:
    """Saves the file and queues it up. Returns the HTTP status and body for the API to send back."""
    document_id = document_id_for(filename)
    content_hash = hashlib.sha256(file_bytes).hexdigest()
    blob_name = blob_name_for(document_id, content_hash, filename)
    store.upload_blob(clients.documents_container, blob_name, file_bytes, content_type)

    job = {"id": job_id, "filename": filename, "blob_name": blob_name, "mime_type": content_type,
           "size_bytes": len(file_bytes), "content_hash": content_hash}

    existing = store.read(clients.cosmos_documents, document_id, document_id)
    if (existing and existing.get("content_hash") == content_hash
            and existing.get("index_version") == AZURE_INDEX_VERSION):
        message = "Document already uploaded and indexed."
        store.create_job(clients.cosmos_jobs, {**job, "status": "complete", "progress": 100,
                                               "message": message, "document_id": document_id})
        return {"status_code": 200, "body": {"job_id": job_id, "filename": filename,
                                             "message": message, "document_id": document_id}}

    queue_job(clients, job)
    return {"status_code": 202, "body": {"job_id": job_id, "filename": filename,
                                         "message": "Document upload started."}}


# --- indexing ---
def _describe_figures(clients: AzureClients, config: Settings, document_id: str,
                      content_hash: str, filename: str, extracted: ExtractedDocument) -> set:
    image_blobs = set()
    for figure in extracted.figures.values():
        if not figure.image:
            continue
        try:
            figure.description = describe_image(clients.openai, config, figure.image,
                                                filename, figure.page, figure.caption) or ""
        except Exception as error:
            LOGGER.warning("Could not describe image %s of %s: %s", figure.id, filename, error)
            continue
        if figure.description:
            figure.blob_name = f"{document_id}/{content_hash[:12]}/{figure.id}.png"
            store.upload_blob(clients.images_container, figure.blob_name, figure.image, "image/png")
            image_blobs.add(figure.blob_name)
    return image_blobs


def process_job(clients: AzureClients, config: Settings, job_id: str) -> None:
    """Indexes one uploaded file, start to finish (the steps are listed at the top of
    this file). Problems with the file itself are recorded on the job. Anything else
    (Azure being down, say) is raised so handle_message can retry it."""
    jobs = clients.cosmos_jobs
    job = store.read(jobs, job_id, job_id)
    if not job:
        return

    filename = job["filename"]
    document_id = document_id_for(filename)
    store.update_job(jobs, job_id, "extracting", 25, "Extracting document text and images...")

    try:
        file_bytes = store.download_blob(clients.documents_container, job["blob_name"])
        layout = clients.document_intelligence if config.uses_document_intelligence else None
        extracted = extract_document(layout, filename, file_bytes,
                                     with_images=config.azure_describe_images)
    # RuntimeError covers a corrupt PDF in the local extractor (PyMuPDF's FileDataError).
    except (OSError, UnicodeDecodeError, ValueError, RuntimeError) as error:
        store.update_job(jobs, job_id, "error", 0, f"Could not read '{filename}'. {error}", error=str(error))
        return

    if not extracted.content.strip():
        store.update_job(jobs, job_id, "error", 0, "No readable text was found in the document.",
                         error="No readable text found")
        return

    image_blobs: set = set()
    if config.azure_describe_images and any(figure.image for figure in extracted.figures.values()):
        store.update_job(jobs, job_id, "describing", 45, "Describing images...")
        image_blobs = _describe_figures(clients, config, document_id, job["content_hash"],
                                        filename, extracted)

    chunks = build_chunks(document_id, filename, extracted,
                          config.azure_chunk_size, config.azure_chunk_overlap)
    if not chunks:
        store.update_job(jobs, job_id, "error", 0, "No readable text was found in the document.",
                         error="No chunks produced")
        return

    store.update_job(jobs, job_id, "indexing", 70, "Embedding and indexing document text...")
    vectors = embed_texts(clients.openai, config, [embedding_text(chunk) for chunk in chunks])
    for chunk, vector in zip(chunks, vectors):
        chunk["content_vector"] = vector
    # Upload the new chunks first and delete the old ones after, so the document is
    # always searchable even while it's being replaced.
    search_index.upload_chunks(clients.search, chunks)
    # Clean up chunks and files left behind by an older version of this document.
    search_index.delete_document_chunks(clients.search, document_id,
                                        keep_ids=frozenset(chunk["id"] for chunk in chunks))
    store.delete_blobs(clients.documents_container, f"{document_id}/", keep=frozenset([job["blob_name"]]))
    store.delete_blobs(clients.images_container, f"{document_id}/", keep=frozenset(image_blobs))

    previous = store.read(clients.cosmos_documents, document_id, document_id) or {}
    same_file = previous.get("content_hash") == job["content_hash"]
    clients.cosmos_documents.upsert_item({
        "id": document_id,
        "filename": filename,
        "blob_name": job["blob_name"],
        "mime_type": job.get("mime_type"),
        "size_bytes": job["size_bytes"],
        "content_hash": job["content_hash"],
        "uploaded_at": previous.get("uploaded_at") if same_file and previous.get("uploaded_at") else store.utc_now(),
        "chunk_count": len(chunks),
        "image_count": len(image_blobs),
        "index_version": AZURE_INDEX_VERSION,
        "metadata": parse_metadata(extracted.content),
    })
    store.update_job(jobs, job_id, "complete", 100, "Document uploaded and indexed successfully.",
                     document_id=document_id)


def delete_document(clients: AzureClients, document_id: str) -> Optional[dict]:
    document = store.read(clients.cosmos_documents, document_id, document_id)
    if not document:
        return None
    search_index.delete_document_chunks(clients.search, document_id)
    store.delete_blobs(clients.documents_container, f"{document_id}/")
    store.delete_blobs(clients.images_container, f"{document_id}/")
    store.delete(clients.cosmos_documents, document_id, document_id)
    return document


def queue_outdated_documents(clients: AzureClients, new_job_id) -> int:
    """Re-indexes any documents that were indexed with an older AZURE_INDEX_VERSION. Their ids stay the same."""
    queued = 0
    for document in store.list_documents(clients.cosmos_documents):
        if document.get("index_version") == AZURE_INDEX_VERSION:
            continue
        queue_job(clients, {
            "id": new_job_id(), "filename": document["filename"], "blob_name": document["blob_name"],
            "mime_type": document.get("mime_type"), "size_bytes": document.get("size_bytes", 0),
            "content_hash": document["content_hash"],
        })
        queued += 1
    return queued


# --- worker ---
def handle_message(clients: AzureClients, config: Settings, message: Any) -> None:
    # The message is only deleted once we're done with it. If the job fails and still
    # has attempts left, we leave the message alone and the queue hands it out again
    # after the visibility timeout.
    try:
        job_id = json.loads(message.content)["job_id"]
    except (ValueError, KeyError, TypeError):
        LOGGER.error("Dropping malformed queue message: %r", message.content)
        clients.queue.delete_message(message)
        return

    try:
        process_job(clients, config, job_id)
    except Exception as error:
        LOGGER.exception("Indexing job %s failed (attempt %s)", job_id, message.dequeue_count)
        if (message.dequeue_count or 1) < MAX_ATTEMPTS:
            store.update_job(clients.cosmos_jobs, job_id, "queued", 10, "Indexing failed, retrying...",
                             error=str(error))
            return  # the message will show up again and get retried
        store.update_job(clients.cosmos_jobs, job_id, "error", 0, "Indexing worker failed.", error=str(error))
    clients.queue.delete_message(message)


def run_worker(clients: AzureClients, config: Settings, stop: threading.Event) -> None:
    # Polls the queue until shutdown. stop.wait() is used instead of time.sleep()
    # so the thread exits straight away when the app stops.
    while not stop.is_set():
        try:
            messages = list(clients.queue.receive_messages(
                max_messages=1, visibility_timeout=VISIBILITY_TIMEOUT_SECONDS))
        except Exception:
            LOGGER.exception("Could not read the indexing queue")
            stop.wait(IDLE_WAIT_SECONDS * 5)
            continue
        if not messages:
            stop.wait(IDLE_WAIT_SECONDS)
            continue
        for message in messages:
            handle_message(clients, config, message)
