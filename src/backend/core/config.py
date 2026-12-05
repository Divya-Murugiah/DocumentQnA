from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


BACKEND_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    app_env: str = "local"
    debug: bool = False

    database_path: Path = Field(default=BACKEND_DIR / "data" / "documents.db")
    upload_dir: Path = Field(default=BACKEND_DIR / "data" / "uploads")

    chunk_size: int = Field(default=300, gt=0)
    chunk_overlap: int = Field(default=50, ge=0)
    top_k: int = Field(default=5, gt=0)

    retrieval_provider: str = "keyword"
    answer_provider: str = "extractive"

    frontend_origin: str = "http://localhost:5173"
    max_file_size: int = Field(default=25 * 1024 * 1024, gt=0)

    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )


settings = Settings()
