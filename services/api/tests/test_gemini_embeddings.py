from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import pytest

from google.genai import errors as genai_errors

from app.core.config import Settings
from app.embeddings.base import (
    EmbeddingDimensionError,
    EmbeddingProviderError,
    EmbeddingTimeoutError,
)
from app.embeddings.factory import get_embedding_provider, reset_embedding_provider_override
from app.embeddings.gemini import GeminiEmbeddingProvider


def _make_mock_client(vectors_by_call):
    client = MagicMock()
    responses = [
        SimpleNamespace(embeddings=[SimpleNamespace(values=v) for v in batch])
        for batch in vectors_by_call
    ]
    client.aio.models.embed_content = AsyncMock(side_effect=responses)
    return client


@pytest.mark.asyncio
async def test_gemini_embed_text_and_query_document_consistency():
    vec = [0.01] * 1536
    client = _make_mock_client([[vec], [vec]])
    provider = GeminiEmbeddingProvider(api_key="test-gemini-key", client=client)

    doc_vec = await provider.embed_text("document content")
    query_vec = await provider.embed_text("search query")

    assert len(doc_vec) == 1536
    assert len(query_vec) == 1536
    assert doc_vec == query_vec
    assert client.aio.models.embed_content.await_count == 2
    for call in client.aio.models.embed_content.await_args_list:
        assert call.kwargs["config"].task_type == "RETRIEVAL_QUERY"
        assert call.kwargs["config"].output_dimensionality == 1536


@pytest.mark.asyncio
async def test_gemini_batching_preserves_order():
    v1, v2, v3 = [0.1] * 1536, [0.2] * 1536, [0.3] * 1536
    client = _make_mock_client([[v1, v2], [v3]])
    provider = GeminiEmbeddingProvider(api_key="test-gemini-key", max_batch_size=2, client=client)

    out = await provider.embed_texts(["a", "b", "c"])
    assert out == [v1, v2, v3]
    assert client.aio.models.embed_content.await_count == 2
    for call in client.aio.models.embed_content.await_args_list:
        assert call.kwargs["config"].task_type == "RETRIEVAL_DOCUMENT"
        assert call.kwargs["config"].output_dimensionality == 1536


@pytest.mark.asyncio
async def test_gemini_rejects_wrong_dimension():
    bad_vec = [0.1] * 768
    client = _make_mock_client([[bad_vec]])
    provider = GeminiEmbeddingProvider(api_key="test-gemini-key", client=client)

    with pytest.raises(EmbeddingDimensionError):
        await provider.embed_text("hello")


@pytest.mark.asyncio
async def test_gemini_retries_transient_503_then_succeeds():
    vec = [0.5] * 1536
    client = MagicMock()
    err_503 = genai_errors.APIError(503, {"error": {"message": "unavailable"}})
    client.aio.models.embed_content = AsyncMock(
        side_effect=[err_503, SimpleNamespace(embeddings=[SimpleNamespace(values=vec)])]
    )
    provider = GeminiEmbeddingProvider(api_key="test-gemini-key", client=client)

    out = await provider.embed_text("retry me")
    assert len(out) == 1536
    assert client.aio.models.embed_content.await_count == 2


@pytest.mark.asyncio
async def test_gemini_quota_exhaustion_raises_clear_error_without_fallback():
    client = MagicMock()
    err_429 = genai_errors.APIError(429, {"error": {"message": "quota exceeded"}})
    client.aio.models.embed_content = AsyncMock(side_effect=[err_429, err_429, err_429])
    provider = GeminiEmbeddingProvider(api_key="test-gemini-key", client=client)

    with pytest.raises(EmbeddingProviderError, match="quota exhausted"):
        await provider.embed_text("rate limited")


@pytest.mark.asyncio
async def test_gemini_timeout_raises_embedding_timeout_error():
    client = MagicMock()
    client.aio.models.embed_content = AsyncMock(side_effect=TimeoutError("timed out"))
    provider = GeminiEmbeddingProvider(api_key="test-gemini-key", timeout=0.05, client=client)

    with pytest.raises(EmbeddingTimeoutError):
        await provider.embed_text("slow")


@pytest.mark.asyncio
async def test_gemini_rejects_empty_input():
    provider = GeminiEmbeddingProvider(api_key="test-gemini-key", client=MagicMock())
    assert await provider.embed_texts([]) == []
    with pytest.raises(EmbeddingProviderError):
        await provider.embed_text("   ")


def test_factory_selects_gemini_and_requires_key_in_production():
    reset_embedding_provider_override()
    prod_settings = Settings(
        APP_ENV="production",
        JWT_SECRET="a" * 64,
        DATABASE_URL="postgresql://u:p@db.neon.tech/neondb?sslmode=require",
        REDIS_URL="rediss://default:p@redis.upstash.io:6379",
        S3_ENDPOINT="https://fly.storage.tigris.dev",
        S3_ACCESS_KEY="prod-key",
        S3_SECRET_KEY="prod-secret",
        FRONTEND_URL="https://lens.vercel.app",
        CORS_ORIGINS=["https://lens.vercel.app"],
        EMBEDDING_PROVIDER="gemini",
        GEMINI_API_KEY="AIza-test-key",
    )
    provider = get_embedding_provider(settings=prod_settings)
    assert isinstance(provider, GeminiEmbeddingProvider)
    assert provider.model_name == "gemini-embedding-001"
    assert provider.dimension == 1536

    missing_key_settings = Settings(
        APP_ENV="production",
        JWT_SECRET="a" * 64,
        DATABASE_URL="postgresql://u:p@db.neon.tech/neondb?sslmode=require",
        REDIS_URL="rediss://default:p@redis.upstash.io:6379",
        S3_ENDPOINT="https://fly.storage.tigris.dev",
        S3_ACCESS_KEY="prod-key",
        S3_SECRET_KEY="prod-secret",
        FRONTEND_URL="https://lens.vercel.app",
        CORS_ORIGINS=["https://lens.vercel.app"],
        EMBEDDING_PROVIDER="gemini",
        GEMINI_API_KEY=None,
    )
    with pytest.raises(EmbeddingProviderError, match="GEMINI_API_KEY"):
        get_embedding_provider(settings=missing_key_settings)
