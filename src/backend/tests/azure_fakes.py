"""In-memory fakes for the Azure SDK clients that azure_infra uses.

They only have the methods azure_infra actually calls, which is enough to test
the Azure backend offline without installing any of the SDKs.
"""
import io
import json
import re
from types import SimpleNamespace
from typing import Callable, Optional

from PIL import Image

from azure_infra.clients import AzureClients


class NotFound(Exception):
    status_code = 404


class FakeCosmosContainer:
    def __init__(self, partition_field: str = "id") -> None:
        self.partition_field = partition_field
        self.items: dict = {}

    def _key(self, item_id: str, partition_key: str) -> tuple:
        return (partition_key, item_id)

    def upsert_item(self, item: dict) -> dict:
        stored = {**item, "_etag": "x", "_ts": 1}
        self.items[self._key(item["id"], item[self.partition_field])] = stored
        return stored

    def read_item(self, item: str, partition_key: str) -> dict:
        try:
            return dict(self.items[self._key(item, partition_key)])
        except KeyError:
            raise NotFound(item) from None

    def delete_item(self, item: str, partition_key: str) -> None:
        if self.items.pop(self._key(item, partition_key), None) is None:
            raise NotFound(item)

    def query_items(self, query: str, parameters: Optional[list] = None, partition_key=None, **_):
        items = list(self.items.values())
        if partition_key is not None:
            items = [item for item in items if item[self.partition_field] == partition_key]
        for parameter in parameters or []:
            field = {"@filename": "filename", "@user": "userId"}[parameter["name"]]
            items = [item for item in items if item.get(field) == parameter["value"]]
        order = re.search(r"ORDER BY c\.(\w+) DESC", query)
        if order:
            items.sort(key=lambda item: item.get(order.group(1)) or 0, reverse=True)
        return iter([dict(item) for item in items])


class FakeBlobContainer:
    def __init__(self) -> None:
        self.blobs: dict = {}

    def upload_blob(self, name: str, data: bytes, overwrite: bool = False, content_settings=None) -> None:
        self.blobs[name] = data

    def download_blob(self, name: str):
        return SimpleNamespace(readall=lambda: self.blobs[name])

    def list_blobs(self, name_starts_with: str = ""):
        return [SimpleNamespace(name=name) for name in list(self.blobs) if name.startswith(name_starts_with)]

    def delete_blob(self, name: str) -> None:
        del self.blobs[name]


class FakeQueue:
    def __init__(self) -> None:
        self.messages: list = []
        self.deleted: list = []

    def send_message(self, content: str) -> None:
        self.messages.append(SimpleNamespace(content=content, dequeue_count=0))

    def receive_messages(self, max_messages: int = 1, visibility_timeout: int = 30):
        batch = self.messages[:max_messages]
        for message in batch:
            message.dequeue_count += 1
        return iter(batch)

    def delete_message(self, message) -> None:
        self.messages.remove(message)
        self.deleted.append(message)


class FakeSearch:
    def __init__(self) -> None:
        self.documents: dict = {}
        self.hits: list = []           # what hybrid searches return
        self.last_query: dict = {}
        self.reject: set = set()

    def merge_or_upload_documents(self, documents: list):
        results = []
        for document in documents:
            ok = document["id"] not in self.reject
            if ok:
                self.documents[document["id"]] = dict(document)
            results.append(SimpleNamespace(key=document["id"], succeeded=ok))
        return results

    def delete_documents(self, documents: list) -> None:
        for document in documents:
            self.documents.pop(document["id"], None)

    def search(self, search_text: str, filter: Optional[str] = None, **kwargs):
        self.last_query = {"search_text": search_text, "filter": filter, **kwargs}
        if filter:
            document_id = re.match(r"document_id eq '(.*)'$", filter).group(1).replace("''", "'")
            return iter([{"id": key} for key, document in self.documents.items()
                         if document["document_id"] == document_id])
        return iter([dict(hit) for hit in self.hits])


class FakeSearchIndexes:
    def __init__(self) -> None:
        self.indexes: list = []

    def create_or_update_index(self, index) -> None:
        self.indexes.append(index)


class FakeOpenAI:
    """embeddings.create always returns the same vectors. Chat replies come from
    `replies` (a list of strings, used one after another), or from `reply(messages)` if you set it."""

    def __init__(self) -> None:
        self.replies: list = []
        self.reply: Optional[Callable] = None
        self.chat_calls: list = []
        self.embedding_calls: list = []
        self.embeddings = SimpleNamespace(create=self._embed)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._chat))

    def _embed(self, model: str, input: list, dimensions: int):
        self.embedding_calls.append(list(input))
        data = [SimpleNamespace(index=index, embedding=[float(index), 0.5]) for index in range(len(input))]
        return SimpleNamespace(data=list(reversed(data)))

    def _chat(self, model: str, messages: list, **kwargs):
        self.chat_calls.append({"model": model, "messages": messages, **kwargs})
        if self.reply is not None:
            content = self.reply(messages)
        else:
            content = self.replies.pop(0) if self.replies else ""
        if isinstance(content, Exception):
            raise content
        if isinstance(content, dict):
            content = json.dumps(content)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


class FakePoller:
    def __init__(self, result) -> None:
        self._result = result
        self.details = {"operation_id": "op-1"}

    def result(self):
        return self._result


class FakeDocumentIntelligence:
    def __init__(self, result: Optional[dict] = None, figure_images: Optional[dict] = None) -> None:
        self.result = result or {}
        self.figure_images = figure_images or {}
        self.calls: list = []

    def begin_analyze_document(self, model_id: str, body: dict, output=None):
        self.calls.append({"model_id": model_id, "body": body, "output": output})
        return FakePoller(self.result)

    def get_analyze_result_figure(self, model_id: str, result_id: str, figure_id: str):
        image = self.figure_images[figure_id]
        if isinstance(image, Exception):
            raise image
        return iter([image[:10], image[10:]])


class FakeBlobService:
    account_name = "teststorage"
    url = "https://teststorage.blob.core.windows.net/"

    def get_user_delegation_key(self, key_start_time, key_expiry_time):
        return "delegation-key"


def png(width: int = 120, height: int = 80) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def make_clients(**overrides) -> AzureClients:
    values = dict(
        blob_service=FakeBlobService(),
        documents_container=FakeBlobContainer(),
        images_container=FakeBlobContainer(),
        queue=FakeQueue(),
        search=FakeSearch(),
        search_indexes=FakeSearchIndexes(),
        cosmos_documents=FakeCosmosContainer(),
        cosmos_jobs=FakeCosmosContainer(),
        cosmos_conversations=FakeCosmosContainer("userId"),
        openai=FakeOpenAI(),
        document_intelligence=FakeDocumentIntelligence(),
    )
    values.update(overrides)
    return AzureClients(**values)
