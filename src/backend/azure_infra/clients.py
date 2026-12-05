"""Sets up the Azure SDK clients, all connected with managed identity.

Settings only give us resource *names* (from the App Service app settings or
.env). We build the endpoints here, so switching to a different resource is
just a settings change, not a code change. There are no keys or connection
strings anywhere. Every client uses DefaultAzureCredential, which ends up being:

  * the user-assigned managed identity (AZURE_CLIENT_ID) on App Service,
  * the system-assigned identity if AZURE_CLIENT_ID is empty, or
  * your `az login` / VS Code account when you run it locally.

The SDK imports are inside the functions, so local mode doesn't need them installed.
"""
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from core.config import Settings, settings

COGNITIVE_SERVICES_SCOPE = "https://cognitiveservices.azure.com/.default"


# --- endpoints ---
def blob_endpoint(config: Settings) -> str:
    return f"https://{config.azure_storage_account_name}.blob.core.windows.net"


def queue_endpoint(config: Settings) -> str:
    return f"https://{config.azure_storage_account_name}.queue.core.windows.net"


def search_endpoint(config: Settings) -> str:
    return f"https://{config.azure_search_service_name}.search.windows.net"


def cosmos_endpoint(config: Settings) -> str:
    return f"https://{config.azure_cosmos_account_name}.documents.azure.com:443/"


def openai_endpoint(config: Settings) -> str:
    # Entra ID auth only works with the account's custom subdomain (Bicep sets it to the account name).
    return f"https://{config.azure_ai_services_name}.openai.azure.com/"


def document_intelligence_endpoint(config: Settings) -> str:
    return f"https://{config.azure_document_intelligence_name}.cognitiveservices.azure.com/"


# --- clients ---
@dataclass
class AzureClients:
    """Everything the Azure backend talks to. The tests swap in fakes that have the same methods."""

    blob_service: Any
    documents_container: Any       # blob container for uploaded files
    images_container: Any          # blob container for images cut out of the documents
    queue: Any
    search: Any
    search_indexes: Any
    cosmos_documents: Any
    cosmos_jobs: Any
    cosmos_conversations: Any
    openai: Any
    document_intelligence: Any


class AzureConfigurationError(RuntimeError):
    pass


# Cached so every client shares one credential and its token cache.
@lru_cache(maxsize=1)
def credential():
    from azure.identity import DefaultAzureCredential

    return DefaultAzureCredential(managed_identity_client_id=settings.azure_client_id or None)


def build_clients(config: Settings = settings) -> AzureClients:  # pragma: no cover - needs a real Azure setup
    missing = config.missing_azure_settings()
    if missing:
        raise AzureConfigurationError(
            "PLATFORM=azure but these settings are empty: " + ", ".join(missing)
        )

    from azure.cosmos import CosmosClient
    from azure.identity import get_bearer_token_provider
    from azure.search.documents import SearchClient
    from azure.search.documents.indexes import SearchIndexClient
    from azure.storage.blob import BlobServiceClient
    from azure.storage.queue import QueueClient
    from openai import AzureOpenAI

    cred = credential()
    document_intelligence = None
    if config.uses_document_intelligence:
        from azure.ai.documentintelligence import DocumentIntelligenceClient
        document_intelligence = DocumentIntelligenceClient(document_intelligence_endpoint(config), credential=cred)

    blob_service = BlobServiceClient(blob_endpoint(config), credential=cred)
    database = CosmosClient(cosmos_endpoint(config), credential=cred).get_database_client(
        config.azure_cosmos_database_name
    )
    return AzureClients(
        blob_service=blob_service,
        documents_container=blob_service.get_container_client(config.azure_storage_documents_container),
        images_container=blob_service.get_container_client(config.azure_storage_images_container),
        queue=QueueClient(queue_endpoint(config), config.azure_storage_queue_name, credential=cred),
        search=SearchClient(search_endpoint(config), config.azure_search_index_name, credential=cred),
        search_indexes=SearchIndexClient(search_endpoint(config), credential=cred),
        cosmos_documents=database.get_container_client(config.azure_cosmos_documents_container),
        cosmos_jobs=database.get_container_client(config.azure_cosmos_jobs_container),
        cosmos_conversations=database.get_container_client(config.azure_cosmos_conversations_container),
        openai=AzureOpenAI(
            azure_endpoint=openai_endpoint(config),
            azure_ad_token_provider=get_bearer_token_provider(cred, COGNITIVE_SERVICES_SCOPE),
            api_version=config.azure_openai_api_version,
            max_retries=5,  # so we back off and retry when we hit 429 rate limits
        ),
        document_intelligence=document_intelligence,  # None unless AZURE_EXTRACTOR=document_intelligence
    )
