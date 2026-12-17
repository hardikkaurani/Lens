"""Google Gemini embedding provider using the official google-genai SDK."""

import asyncio
import logging
from typing import Optional

from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from app.embeddings.base import (
    EmbeddingDimensionError,
    EmbeddingProviderError,
    EmbeddingTimeoutError,
    validate_embedding_vector,
)

logger = logging.getLogger(__name__)

_DEFAULT_GEMINI_MODEL = "gemini-embedding-001"
_MAX_RETRIES = 3


def _is_transient_error(exc: Exception) -> bool:
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError, OSError)):
        return True
    if isinstance(exc, genai_errors.APIError):
        code = getattr(exc, "code", None)
        return code in (429, 500, 502, 503, 504)
    return False


class GeminiEmbeddingProvider:
    """Async embedding provider backed by Google's google-genai SDK."""

    def __init__(
        self,
        api_key: str,
        *,
        model_name: str = _DEFAULT_GEMINI_MODEL,
        dimension: int = 1536,
        timeout: float = 10.0,
        max_batch_size: int = 32,
        client: Optional[genai.Client] = None,
    ) -> None:
        if not api_key or not api_key.strip():
            raise EmbeddingProviderError("GEMINI_API_KEY must be a non-empty string.")
        self._model_name = model_name or _DEFAULT_GEMINI_MODEL
        self._dimension = dimension
        self._timeout = timeout
        self._max_batch_size = max(1, max_batch_size)
        self._client = client or genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=max(1000, int(timeout * 1000))),
        )

    @property
    def dimension(self) -> int:
        return self._dimension

    @property
    def model_name(self) -> str:
        return self._model_name

    async def embed_text(self, text: str, *, task_type: Optional[str] = "RETRIEVAL_QUERY") -> list[float]:
        if not isinstance(text, str) or not text.strip():
            raise EmbeddingProviderError("Input text for embedding must be a non-empty string.")
        vectors = await self.embed_texts([text], task_type=task_type)
        return vectors[0]

    async def embed_texts(self, texts: list[str], *, task_type: Optional[str] = "RETRIEVAL_DOCUMENT") -> list[list[float]]:
        if not texts:
            return []
        for idx, t in enumerate(texts):
            if not isinstance(t, str) or not t.strip():
                raise EmbeddingProviderError(f"Input text at index {idx} must be a non-empty string.")

        results: list[list[float]] = []
        for start in range(0, len(texts), self._max_batch_size):
            batch = texts[start : start + self._max_batch_size]
            batch_vectors = await self._embed_batch_with_retry(batch, task_type=task_type)
            results.extend(batch_vectors)
        return results

    async def _embed_batch_with_retry(self, batch: list[str], *, task_type: Optional[str] = None) -> list[list[float]]:
        last_exc: Optional[Exception] = None
        for attempt in range(_MAX_RETRIES):
            try:
                response = await asyncio.wait_for(
                    self._client.aio.models.embed_content(
                        model=self._model_name,
                        contents=batch,
                        config=types.EmbedContentConfig(
                            output_dimensionality=self._dimension,
                            task_type=task_type,
                        ),
                    ),
                    timeout=self._timeout,
                )
                embeddings = getattr(response, "embeddings", None)
                if not embeddings or len(embeddings) != len(batch):
                    raise EmbeddingProviderError(
                        f"Gemini returned {len(embeddings) if embeddings else 0} embeddings for batch of {len(batch)}."
                    )
                return [
                    validate_embedding_vector(list(emb.values), expected_dim=self._dimension)
                    for emb in embeddings
                ]
            except (TimeoutError, asyncio.TimeoutError) as exc:
                last_exc = exc
                if attempt == _MAX_RETRIES - 1:
                    raise EmbeddingTimeoutError(
                        f"Gemini embedding request timed out after {self._timeout}s."
                    ) from exc
            except genai_errors.APIError as exc:
                last_exc = exc
                code = getattr(exc, "code", None)
                if code == 429:
                    if attempt == _MAX_RETRIES - 1:
                        raise EmbeddingProviderError(
                            "Gemini free-tier quota exhausted (HTTP 429). Request aborted without paid fallback."
                        ) from exc
                elif not _is_transient_error(exc) or attempt == _MAX_RETRIES - 1:
                    raise EmbeddingProviderError(
                        f"Gemini embedding API error ({code}): {type(exc).__name__}"
                    ) from exc
            except (EmbeddingDimensionError, EmbeddingProviderError):
                raise
            except Exception as exc:
                last_exc = exc
                if not _is_transient_error(exc) or attempt == _MAX_RETRIES - 1:
                    raise EmbeddingProviderError(
                        f"Gemini embedding request failed: {type(exc).__name__}"
                    ) from exc

            await asyncio.sleep(0.2 * (2**attempt))

        raise EmbeddingProviderError(f"Gemini embedding failed: {type(last_exc).__name__}")
