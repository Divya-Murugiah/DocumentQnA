"""All the app's settings, read from src/backend/.env or the environment.

Every field below can be set with the same name in upper case (CHUNK_SIZE,
AZURE_SEARCH_INDEX_NAME and so on). Import `settings` rather than creating a new
Settings(), so the whole app reads the same values.
"""
from pathlib import Path
from typing import Literal, Optional

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


BACKEND_DIR = Path(__file__).resolve().parent.parent

# These have to be filled in when PLATFORM=azure. Each one is just the *name* of a
# resource, never a URL or a key. The code works out the endpoints from the names
# and connects using managed identity, so if a resource gets renamed you only need
# to update the app setting.
REQUIRED_AZURE_SETTINGS = (
    "azure_storage_account_name",
    "azure_storage_documents_container",
    "azure_storage_images_container",
    "azure_storage_queue_name",
    "azure_search_service_name",
    "azure_search_index_name",
    "azure_cosmos_account_name",
    "azure_cosmos_database_name",
    "azure_cosmos_conversations_container",
    "azure_cosmos_documents_container",
    "azure_cosmos_jobs_container",
    "azure_ai_services_name",
    "azure_chat_deployment",
    "azure_embedding_deployment",
)

REQUIRED_AUTH_SETTINGS = ("auth_tenant_id", "auth_api_client_id", "auth_spa_client_id")


class Settings(BaseSettings):
    app_env: str = "local"
    debug: bool = False

    # "local" runs offline with SQLite, keyword search and extractive answers.
    # "azure" uses Blob, Document Intelligence, Foundry models, AI Search and Cosmos DB.
    platform: str = "local"

    database_path: Path = Field(default=BACKEND_DIR / "data" / "documents.db")
    upload_dir: Path = Field(default=BACKEND_DIR / "data" / "uploads")

    # Chunk sizes are in characters. Local chunks are kept small so keyword matches
    # stay precise; the answer itself comes from the whole section anyway.
    chunk_size: int = Field(default=300, gt=0)
    chunk_overlap: int = Field(default=50, ge=0)
    top_k: int = Field(default=5, gt=0)

    retrieval_provider: str = "keyword"
    answer_provider: str = "extractive"

    frontend_origin: str = "http://localhost:5173"
    max_file_size: int = Field(default=25 * 1024 * 1024, gt=0)

    # --- Azure (PLATFORM=azure only) ---
    # Client ID of the user-assigned managed identity. If you leave it empty we fall
    # back to the system-assigned identity, or your `az login` account when running locally.
    azure_client_id: str = ""

    azure_storage_account_name: str = ""
    azure_storage_documents_container: str = ""
    azure_storage_images_container: str = ""
    azure_storage_queue_name: str = ""

    azure_search_service_name: str = ""
    azure_search_index_name: str = ""

    azure_cosmos_account_name: str = ""
    azure_cosmos_database_name: str = ""
    azure_cosmos_conversations_container: str = ""
    azure_cosmos_documents_container: str = ""
    azure_cosmos_jobs_container: str = ""

    # The Foundry (Azure AI Services) account where the models are deployed.
    azure_ai_services_name: str = ""
    # How text is pulled out of PDF and Word files:
    #   local                  - PyMuPDF / python-docx, the same as PLATFORM=local. No per-page cost.
    #   document_intelligence  - the Layout model. Better tables and headings, and finds
    #                            images to describe, but is billed per page.
    azure_extractor: Literal["local", "document_intelligence"] = "local"
    # Only needed when azure_extractor=document_intelligence. Normally the same account
    # as above, since AI Services comes with Document Intelligence.
    azure_document_intelligence_name: str = ""
    azure_openai_api_version: str = "2024-10-21"
    azure_chat_deployment: str = ""
    azure_embedding_deployment: str = ""
    # Model used to describe images. Leave it empty to just use the chat model.
    azure_vision_deployment: str = ""

    # Tuning knobs (these aren't resource names).
    azure_embedding_dimensions: int = Field(default=1536, gt=0)
    azure_chunk_size: int = Field(default=1000, gt=0)
    azure_chunk_overlap: int = Field(default=150, ge=0)
    azure_describe_images: bool = True
    azure_search_candidates: int = Field(default=20, gt=0)
    # The semantic ranker scores from 0 to 4. Anything below this counts as not relevant.
    azure_min_reranker_score: float = Field(default=1.5, ge=0, le=4)
    azure_answer_max_sections: int = Field(default=3, gt=0)
    azure_history_turns: int = Field(default=6, ge=0)
    # Leave empty to not send a temperature at all - reasoning models need that.
    azure_chat_temperature: str = "0"

    # --- Entra ID sign-in (only honoured when PLATFORM=azure) ---
    auth_enabled: bool = False
    auth_tenant_id: str = ""
    auth_api_client_id: str = ""   # the app registration for this API
    auth_spa_client_id: str = ""   # the app registration the browser signs in with
    auth_api_scope: str = ""       # defaults to api://<auth_api_client_id>/access_as_user

    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    @property
    def is_azure(self) -> bool:
        return self.platform.strip().lower() == "azure"

    @property
    def uses_document_intelligence(self) -> bool:
        return self.azure_extractor == "document_intelligence"

    @property
    def auth_required(self) -> bool:
        return self.is_azure and self.auth_enabled

    @property
    def api_scope(self) -> str:
        return self.auth_api_scope or f"api://{self.auth_api_client_id}/access_as_user"

    def missing_azure_settings(self) -> list:
        """Names (as env vars) of the Azure settings that still need filling in, so the
        startup error tells you exactly what to add."""
        required = list(REQUIRED_AZURE_SETTINGS)
        if self.uses_document_intelligence:
            required.append("azure_document_intelligence_name")
        if self.auth_enabled:
            required += REQUIRED_AUTH_SETTINGS
        return [name.upper() for name in required if not str(getattr(self, name)).strip()]

    def vision_deployment(self) -> Optional[str]:
        return self.azure_vision_deployment or self.azure_chat_deployment or None


settings = Settings()
