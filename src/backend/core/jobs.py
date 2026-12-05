"""The indexing job queue, kept in the indexing_jobs table."""
import sqlite3
from typing import Optional


class JobQueueMixin:
    """Job queue methods that get mixed into DocumentDatabase. They use its _connect()."""

    def _connect(self) -> sqlite3.Connection:  # DocumentDatabase provides this
        raise NotImplementedError

    def create_indexing_job(
        self,
        job_id: str,
        filename: str,
        stored_path: str,
        mime_type: str,
        size_bytes: int,
        content_hash: str,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT OR REPLACE INTO indexing_jobs
                    (id, filename, stored_path, mime_type, size_bytes,
                     content_hash, status, progress, message)
                VALUES (?, ?, ?, ?, ?, ?, 'queued', 10, 'Waiting to index...')
                """,
                (job_id, filename, stored_path, mime_type, size_bytes, content_hash),
            )

    def claim_next_job(self) -> Optional[dict]:
        """Takes the oldest queued job and marks it "processing". There's only one
        worker thread, so we don't need to worry about two workers grabbing the same job."""
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM indexing_jobs
                WHERE status = 'queued'
                ORDER BY created_at ASC
                LIMIT 1
                """
            ).fetchone()
            if not row:
                return None

            connection.execute(
                """
                UPDATE indexing_jobs
                SET status = 'processing', progress = 25,
                    message = 'Extracting document text...', updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (row["id"],),
            )
            return dict(row)

    def update_job(self, job_id: str, status: str, progress: int, message: str, document_id: Optional[int] = None, error: Optional[str] = None) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE indexing_jobs
                SET status = ?, progress = ?, message = ?, document_id = ?,
                    error = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (status, progress, message, document_id, error, job_id),
            )

    def get_job(self, job_id: str) -> Optional[dict]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM indexing_jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            return dict(row) if row else None

    def recover_jobs(self) -> None:
        """Called on startup. A job still marked "processing" means the app stopped in
        the middle of it, so we put it back in the queue. This is why a crash never
        loses an upload."""
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE indexing_jobs
                SET status = 'queued', progress = 10,
                    message = 'Waiting to resume indexing...', updated_at = CURRENT_TIMESTAMP
                WHERE status = 'processing'
                """
            )
