"""Start the server from here with `uvicorn main:app`.

The PLATFORM setting (in .env, or in the App Service app settings) decides which
backend gets loaded:
  local  - app.py, which runs fully offline with SQLite, keyword search and extractive answers
  azure  - azure_infra/api.py, which uses Blob, Document Intelligence, Foundry, AI Search and Cosmos DB

We only import the one we need, so you don't have to install the Azure SDKs to run locally.
"""
from core.config import settings

if settings.is_azure:
    from azure_infra.api import app  # noqa: F401
else:
    from app import app  # noqa: F401
