"""Everything that calls the Foundry models: embeddings, image descriptions and chat.

The deployment names come from settings (AZURE_EMBEDDING_DEPLOYMENT,
AZURE_CHAT_DEPLOYMENT and AZURE_VISION_DEPLOYMENT), and the client signs in with
managed identity (see clients.py).
"""
import base64
import io
import json
import logging
from typing import Any, Optional

from core.config import Settings

LOGGER = logging.getLogger("document-qna.azure.models")

EMBEDDING_BATCH_SIZE = 16
MIN_IMAGE_SIDE = 48  # anything smaller is usually a logo, bullet or divider line
DECORATIVE = "DECORATIVE"

IMAGE_PROMPT = (
    "This image comes from page {page} of the document '{filename}'.{caption}\n"
    "Describe it so it can be found by search and used to answer questions. "
    "Copy all visible text, numbers, labels and units exactly. For charts give the "
    "axes, series and the key values or trends; for tables give the rows; for "
    "diagrams and flowcharts describe each step and how they connect. "
    "Do not guess at anything you cannot read. "
    f"If the image is purely decorative (a logo, photo with no information, "
    f"border or icon) reply with only the word {DECORATIVE}."
)


def embed_texts(openai: Any, config: Settings, texts: list) -> list:
    # Embeds in small batches. The response isn't guaranteed to come back in the
    # same order, so we sort by index to keep each vector next to its text.
    vectors: list = []
    for start in range(0, len(texts), EMBEDDING_BATCH_SIZE):
        batch = texts[start:start + EMBEDDING_BATCH_SIZE]
        response = openai.embeddings.create(
            model=config.azure_embedding_deployment,
            input=batch,
            dimensions=config.azure_embedding_dimensions,
        )
        vectors.extend(item.embedding for item in sorted(response.data, key=lambda item: item.index))
    return vectors


def _image_too_small(image: bytes) -> bool:
    try:
        from PIL import Image

        with Image.open(io.BytesIO(image)) as picture:
            return min(picture.size) < MIN_IMAGE_SIDE
    except Exception:
        return False


def describe_image(openai: Any, config: Settings, image: bytes, filename: str,
                   page: int, caption: str = "") -> Optional[str]:
    """Describes an image in words so it can be indexed. Returns None if the image doesn't tell us anything useful."""
    deployment = config.vision_deployment()
    if not deployment or _image_too_small(image):
        return None
    data_url = "data:image/png;base64," + base64.b64encode(image).decode("ascii")
    prompt = IMAGE_PROMPT.format(
        page=page, filename=filename,
        caption=f" Its caption is: \"{caption}\"." if caption else "",
    )
    response = openai.chat.completions.create(
        model=deployment,
        messages=[{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": data_url, "detail": "high"}},
            ],
        }],
        max_completion_tokens=1000,
        **_temperature(config),
    )
    text = (response.choices[0].message.content or "").strip()
    if not text or text.upper().strip(". ") == DECORATIVE:
        return None
    return text


def chat_json(openai: Any, config: Settings, system: str, user: str) -> dict:
    """Runs a chat completion that should come back as a JSON object. Returns {} if it doesn't."""
    response = openai.chat.completions.create(
        model=config.azure_chat_deployment,
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        response_format={"type": "json_object"},
        **_temperature(config),
    )
    content = response.choices[0].message.content or "{}"
    try:
        parsed = json.loads(content)
    except ValueError:
        LOGGER.warning("Model returned invalid JSON: %r", content[:200])
        return {}
    return parsed if isinstance(parsed, dict) else {}


def chat_text(openai: Any, config: Settings, system: str, user: str) -> str:
    response = openai.chat.completions.create(
        model=config.azure_chat_deployment,
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        **_temperature(config),
    )
    return (response.choices[0].message.content or "").strip()


def _temperature(config: Settings) -> dict:
    # Reasoning models won't accept a temperature, so leave AZURE_CHAT_TEMPERATURE empty for those.
    value = config.azure_chat_temperature.strip()
    return {"temperature": float(value)} if value else {}
