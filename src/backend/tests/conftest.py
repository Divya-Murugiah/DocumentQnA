import os
import tempfile
from pathlib import Path

import pytest

# app.py sets up its database and upload folder as soon as it's imported, so we
# have to point them at a temp directory before anything imports core.config.
# (Real environment variables win over the backend .env file, which is why this works.)
_SESSION_DIR = Path(tempfile.mkdtemp(prefix="document-qna-tests-"))
os.environ["DATABASE_PATH"] = str(_SESSION_DIR / "documents.db")
os.environ["UPLOAD_DIR"] = str(_SESSION_DIR / "uploads")
os.environ["DEBUG"] = "false"

from core.database import DocumentDatabase  # noqa: E402


LEAVE_POLICY = """Leave Policy
Owner: HR | Version: 2.0
1. Annual leave
Employees receive 20 working days of annual leave per year.
Annual leave requests must be submitted to your manager two weeks in advance.
2. Sick leave
Employees may take up to five days of paid sick leave per year without a medical certificate.
3. Parental leave
Primary carers receive sixteen weeks of paid parental leave after one year of service.
"""

SECURITY_POLICY = """Information Security Policy
1. Passwords
Passwords must be at least 12 characters long and rotated every 90 days.
2. Laptops
Company laptops must use full disk encryption and screen locks.
"""


@pytest.fixture
def db(tmp_path) -> DocumentDatabase:
    return DocumentDatabase(str(tmp_path / "test.db"))


@pytest.fixture
def add_document(db, tmp_path):
    """Indexes `content` under `filename` and returns the new document's id."""

    def _add(filename: str, content: str, content_hash: str = None, **kwargs) -> int:
        stored = tmp_path / f"stored-{filename}"
        stored.write_text(content, encoding="utf-8")
        return db.replace_document(
            filename=filename,
            stored_path=str(stored),
            mime_type="text/plain",
            size_bytes=len(content),
            content=content,
            content_hash=content_hash or f"hash-{filename}-{len(content)}",
            chunk_size=kwargs.pop("chunk_size", 300),
            chunk_overlap=kwargs.pop("chunk_overlap", 50),
            **kwargs,
        )

    return _add
