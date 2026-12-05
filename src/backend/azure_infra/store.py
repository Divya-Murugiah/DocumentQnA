"""Reading and writing Cosmos DB records (documents, indexing jobs, conversations) and Blob files.

Container names come from settings. Bicep creates the containers with these partition keys:
  documents      /id
  jobs           /id      (items expire after 7 days)
  conversations  /userId  (each user's chats live in one partition)
"""
import datetime as dt
import logging
from typing import Any, Optional
from urllib.parse import quote

LOGGER = logging.getLogger("document-qna.azure.store")

SAS_LIFETIME = dt.timedelta(minutes=15)
MAX_CONVERSATIONS_PER_USER = 100


def utc_now() -> str:
    # Matches SQLite's CURRENT_TIMESTAMP format, since the frontend already knows how to show that.
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def is_not_found(error: Exception) -> bool:
    return getattr(error, "status_code", None) == 404


def public(item: Optional[dict]) -> Optional[dict]:
    """Strips out the Cosmos system fields (_rid, _etag, _ts and friends)."""
    if item is None:
        return None
    return {key: value for key, value in item.items() if not key.startswith("_")}


# --- generic ---
def read(container: Any, item_id: str, partition_key: str) -> Optional[dict]:
    try:
        return public(container.read_item(item=item_id, partition_key=partition_key))
    except Exception as error:
        if is_not_found(error):
            return None
        raise


def delete(container: Any, item_id: str, partition_key: str) -> bool:
    try:
        container.delete_item(item=item_id, partition_key=partition_key)
        return True
    except Exception as error:
        if is_not_found(error):
            return False
        raise


# --- documents ---
def list_documents(container: Any) -> list:
    items = container.query_items(
        query="SELECT * FROM c ORDER BY c.uploaded_at DESC",
        enable_cross_partition_query=True,
    )
    return [public(item) for item in items]


def find_document_by_filename(container: Any, filename: str) -> Optional[dict]:
    items = list(container.query_items(
        query="SELECT * FROM c WHERE c.filename = @filename",
        parameters=[{"name": "@filename", "value": filename}],
        enable_cross_partition_query=True,
    ))
    return public(items[0]) if items else None


# --- jobs ---
def create_job(container: Any, job: dict) -> dict:
    now = utc_now()
    item = {"status": "queued", "progress": 10, "message": "Waiting to index...",
            "document_id": None, "error": None, "created_at": now, "updated_at": now, **job}
    container.upsert_item(item)
    return item


def update_job(container: Any, job_id: str, status: str, progress: int, message: str,
               document_id: Optional[str] = None, error: Optional[str] = None) -> None:
    job = read(container, job_id, job_id)
    if job is None:
        return
    job.update(status=status, progress=progress, message=message,
               document_id=document_id, error=error, updated_at=utc_now())
    container.upsert_item(job)


# --- conversations ---
def list_conversations(container: Any, user_id: str) -> list:
    items = container.query_items(
        query="SELECT * FROM c WHERE c.userId = @user ORDER BY c.updatedAt DESC",
        parameters=[{"name": "@user", "value": user_id}],
        partition_key=user_id,
        max_item_count=MAX_CONVERSATIONS_PER_USER,
    )
    conversations = []
    for item in items:
        conversation = public(item)
        conversation.pop("userId", None)
        conversations.append(conversation)
        if len(conversations) >= MAX_CONVERSATIONS_PER_USER:
            break
    return conversations


def get_conversation(container: Any, user_id: str, conversation_id: str) -> Optional[dict]:
    conversation = read(container, conversation_id, user_id)
    if conversation is not None:
        conversation.pop("userId", None)
    return conversation


def save_conversation(container: Any, user_id: str, conversation: dict) -> None:
    # Don't save the typing flag - it only matters to the UI.
    messages = [{key: value for key, value in message.items() if key != "animate"}
                for message in conversation.get("messages", [])]
    container.upsert_item({**conversation, "messages": messages, "userId": user_id})


# --- blobs ---
def _content_settings(content_type: Optional[str]) -> Any:
    if not content_type:
        return None
    try:
        from azure.storage.blob import ContentSettings
    except ImportError:  # the tests don't install the SDK
        return {"content_type": content_type}
    return ContentSettings(content_type=content_type)


def upload_blob(container: Any, name: str, data: bytes, content_type: Optional[str] = None) -> None:
    container.upload_blob(name, data, overwrite=True,
                          content_settings=_content_settings(content_type))


def download_blob(container: Any, name: str) -> bytes:
    return container.download_blob(name).readall()


def delete_blobs(container: Any, prefix: str, keep: frozenset = frozenset()) -> int:
    # Deletes every blob under the prefix (one document's folder) apart from those in keep.
    deleted = 0
    for blob in container.list_blobs(name_starts_with=prefix):
        if blob.name not in keep:
            container.delete_blob(blob.name)
            deleted += 1
    return deleted


def read_only_url(blob_service: Any, container_name: str, blob_name: str, filename: str) -> str:
    """Makes a link to view a blob that expires soon. It's signed with a user delegation
    key (so managed identity, not the account key), and the browser opens it in a new tab."""
    start = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5)
    expiry = start + SAS_LIFETIME
    delegation_key = blob_service.get_user_delegation_key(key_start_time=start, key_expiry_time=expiry)
    token = generate_sas(blob_service.account_name, container_name, blob_name,
                         delegation_key, start, expiry, filename)
    return f"{blob_service.url.rstrip('/')}/{container_name}/{quote(blob_name)}?{token}"


def generate_sas(account_name: str, container_name: str, blob_name: str, delegation_key: Any,
                 start: dt.datetime, expiry: dt.datetime, filename: str) -> str:  # pragma: no cover - needs the real SDK
    from azure.storage.blob import BlobSasPermissions, generate_blob_sas

    return generate_blob_sas(
        account_name=account_name, container_name=container_name, blob_name=blob_name,
        user_delegation_key=delegation_key, permission=BlobSasPermissions(read=True),
        start=start, expiry=expiry, content_disposition=f'inline; filename="{filename}"',
    )
