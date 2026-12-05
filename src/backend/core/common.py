"""Small helpers used by both backends - the local one (app.py) and the Azure one (azure_infra/api.py)."""
import re

from fastapi.responses import JSONResponse


NOT_FOUND_MESSAGE = (
    "I couldn't find an answer to that in your documents. Could you give a bit more "
    "detail or rephrase your question? For example, mention the policy or topic "
    "you're asking about."
)


def sanitize_filename(filename: str) -> str:
    # Anything other than letters, digits, dots, dashes and underscores becomes "_",
    # so a name like "../../etc/passwd" can't escape the upload folder.
    # The frontend copies this rule in ChatPage.tsx (isSameUploadedFile), so keep the two in step.
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename)
    safe_name = safe_name.strip(".")
    return safe_name or "document"


def error_response(message: str, status_code: int, **extra):
    return JSONResponse(
        status_code=status_code,
        content={"error": message, **extra},
    )
