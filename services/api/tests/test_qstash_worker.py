"""Stage 20.4C Tests: Event-driven QStash job execution, signature verification, and atomic claims."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import uuid

import httpx
import jwt
import pytest
from pydantic import ValidationError

from app.core.config import Settings, get_settings
from app.db.models import Capture, ProcessingStatus, SourceType
from app.main import app
from app.queue.internal_router import (
    STALE_PROCESSING_TIMEOUT,
    claim_capture_for_processing,
)
from app.queue.job import enqueue_url_ingest_job


def _make_qstash_jwt(body: str, signing_key: str, url: str = "https://api.lens.example/internal/jobs/process") -> str:
    now = int(time.time())
    body_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
    # qstash.Receiver accepts base64url(sha256(body)) or hex depending on version; compute standard base64url without padding
    import base64

    digest_b64 = base64.urlsafe_b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode("ascii").rstrip("=")
    payload = {
        "iss": "Upstash",
        "sub": url,
        "exp": now + 300,
        "nbf": now - 10,
        "iat": now,
        "jti": str(uuid.uuid4()),
        "body": digest_b64,
    }
    return jwt.encode(payload, signing_key, algorithm="HS256")


class _FakeScalarResult:
    def __init__(self, obj=None, rowcount: int = 0):
        self._obj = obj
        self.rowcount = rowcount

    def scalar_one_or_none(self):
        return self._obj


class _FakeClaimSession:
    def __init__(self, store: dict[uuid.UUID, Capture]):
        self.store = store

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def begin(self):
        return self

    async def execute(self, stmt):
        sql = str(stmt)
        if sql.lstrip().upper().startswith("SELECT"):
            # Extract capture_id from compiled params
            cap_id = stmt.compile().params.get("id_1")
            return _FakeScalarResult(obj=self.store.get(cap_id))
        if sql.lstrip().upper().startswith("UPDATE"):
            params = stmt.compile().params
            cap_id = params.get("id_1")
            cap = self.store.get(cap_id)
            if cap is None:
                return _FakeScalarResult(rowcount=0)
            now = datetime.now(timezone.utc)
            stale_cutoff = now - STALE_PROCESSING_TIMEOUT
            is_pending = cap.processing_status == ProcessingStatus.PENDING
            is_stale_processing = (
                cap.processing_status == ProcessingStatus.PROCESSING
                and cap.updated_at is not None
                and cap.updated_at < stale_cutoff
            )
            if is_pending or is_stale_processing:
                cap.processing_status = ProcessingStatus.PROCESSING
                cap.updated_at = now
                return _FakeScalarResult(rowcount=1)
            return _FakeScalarResult(rowcount=0)
        return _FakeScalarResult()


@pytest.mark.asyncio
async def test_qstash_unauthorized_direct_invocation_rejected() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/internal/jobs/process",
            json={"job_type": "capture.url_ingest", "capture_id": str(uuid.uuid4())},
        )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_qstash_invalid_signature_rejected() -> None:
    settings = get_settings()
    with (
        patch.object(settings, "QSTASH_CURRENT_SIGNING_KEY", "sig_current_test_key_1234567890_32bytes"),
        patch.object(settings, "QSTASH_NEXT_SIGNING_KEY", "sig_next_test_key_1234567890"),
        patch.object(settings, "QSTASH_WORKER_BASE_URL", "https://api.lens.example"),
    ):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/internal/jobs/process",
                content=json.dumps({"job_type": "capture.url_ingest", "capture_id": str(uuid.uuid4())}),
                headers={"Upstash-Signature": "invalid.jwt.token", "Content-Type": "application/json"},
            )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_qstash_valid_signature_and_malformed_message() -> None:
    settings = get_settings()
    key = "sig_current_test_key_1234567890_32bytes"
    raw_body = json.dumps({"job_type": "unknown.type"})
    sig = _make_qstash_jwt(raw_body, key)
    with (
        patch.object(settings, "QSTASH_CURRENT_SIGNING_KEY", key),
        patch.object(settings, "QSTASH_NEXT_SIGNING_KEY", "sig_next_test_key_1234567890"),
        patch.object(settings, "QSTASH_WORKER_BASE_URL", "https://api.lens.example"),
    ):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/internal/jobs/process",
                content=raw_body,
                headers={"Upstash-Signature": sig, "Content-Type": "application/json"},
            )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_qstash_valid_signature_successful_processing() -> None:
    settings = get_settings()
    key = "sig_current_test_key_1234567890_32bytes"
    cap_id = uuid.uuid4()
    raw_body = json.dumps({"job_type": "capture.url_ingest", "capture_id": str(cap_id)})
    sig = _make_qstash_jwt(raw_body, key)

    with (
        patch.object(settings, "QSTASH_CURRENT_SIGNING_KEY", key),
        patch.object(settings, "QSTASH_NEXT_SIGNING_KEY", "sig_next_test_key_1234567890"),
        patch.object(settings, "QSTASH_WORKER_BASE_URL", "https://api.lens.example"),
        patch("app.queue.internal_router.claim_capture_for_processing", new=AsyncMock(return_value=("claimed", uuid.uuid4(), datetime.now(timezone.utc)))),
        patch("worker.processor.process_url_capture", new=AsyncMock(return_value=True)),
    ):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/internal/jobs/process",
                content=raw_body,
                headers={"Upstash-Signature": sig, "Content-Type": "application/json"},
            )
    assert resp.status_code == 200
    assert resp.json()["status"] == "completed"


@pytest.mark.asyncio
async def test_qstash_duplicate_completed_and_concurrent_processing_and_tenant_isolation() -> None:
    settings = get_settings()
    key = "sig_current_test_key_1234567890_32bytes"
    cap_id = uuid.uuid4()
    raw_body = json.dumps({"job_type": "capture.url_ingest", "capture_id": str(cap_id)})
    sig = _make_qstash_jwt(raw_body, key)

    with (
        patch.object(settings, "QSTASH_CURRENT_SIGNING_KEY", key),
        patch.object(settings, "QSTASH_NEXT_SIGNING_KEY", "sig_next_test_key_1234567890"),
        patch.object(settings, "QSTASH_WORKER_BASE_URL", "https://api.lens.example"),
    ):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            with patch("app.queue.internal_router.claim_capture_for_processing", new=AsyncMock(return_value=("already_completed", uuid.uuid4(), None))):
                r1 = await client.post("/internal/jobs/process", content=raw_body, headers={"Upstash-Signature": sig})
                assert r1.status_code == 200
                assert r1.json()["status"] == "already_completed"

            with patch("app.queue.internal_router.claim_capture_for_processing", new=AsyncMock(return_value=("already_processing", uuid.uuid4(), None))):
                r2 = await client.post("/internal/jobs/process", content=raw_body, headers={"Upstash-Signature": sig})
                assert r2.status_code == 409

            with patch("app.queue.internal_router.claim_capture_for_processing", new=AsyncMock(return_value=("unowned", None, None))):
                r3 = await client.post("/internal/jobs/process", content=raw_body, headers={"Upstash-Signature": sig})
                assert r3.status_code == 200
                assert r3.json()["status"] == "abandoned_unowned"


@pytest.mark.asyncio
async def test_qstash_retryable_vs_permanent_failures() -> None:
    settings = get_settings()
    key = "sig_current_test_key_1234567890_32bytes"
    cap_id = uuid.uuid4()
    raw_body = json.dumps({"job_type": "capture.file_ingest", "capture_id": str(cap_id)})
    sig = _make_qstash_jwt(raw_body, key)

    with (
        patch.object(settings, "QSTASH_CURRENT_SIGNING_KEY", key),
        patch.object(settings, "QSTASH_NEXT_SIGNING_KEY", "sig_next_test_key_1234567890"),
        patch.object(settings, "QSTASH_WORKER_BASE_URL", "https://api.lens.example"),
        patch("app.queue.internal_router.claim_capture_for_processing", new=AsyncMock(return_value=("claimed", uuid.uuid4(), datetime.now(timezone.utc)))),
    ):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            with patch("worker.processor.process_file_capture", new=AsyncMock(side_effect=TimeoutError("upstream timeout"))):
                r_trans = await client.post("/internal/jobs/process", content=raw_body, headers={"Upstash-Signature": sig})
                assert r_trans.status_code == 503

            with patch("worker.processor.process_file_capture", new=AsyncMock(return_value=False)):
                r_perm = await client.post("/internal/jobs/process", content=raw_body, headers={"Upstash-Signature": sig})
                assert r_perm.status_code == 200
                assert r_perm.json()["status"] == "failed_permanent"


@pytest.mark.asyncio
async def test_atomic_claim_and_stuck_job_recovery() -> None:
    cap_id = uuid.uuid4()
    owner_id = uuid.uuid4()
    store = {
        cap_id: Capture(
            id=cap_id,
            user_id=owner_id,
            source_type=SourceType.URL,
            processing_status=ProcessingStatus.PENDING,
            updated_at=datetime.now(timezone.utc),
        )
    }
    factory = lambda: _FakeClaimSession(store)

    state1, uid1, ts1 = await claim_capture_for_processing(cap_id, session_factory=factory)
    assert state1 == "claimed"
    assert uid1 == owner_id
    assert ts1 is not None
    assert store[cap_id].processing_status == ProcessingStatus.PROCESSING

    # Concurrent duplicate claim while fresh PROCESSING must fail to claim
    state2, _, ts2 = await claim_capture_for_processing(cap_id, session_factory=factory)
    assert state2 == "already_processing"
    assert ts2 is None

    # Stuck job older than STALE_PROCESSING_TIMEOUT must be reclaimed
    store[cap_id].updated_at = datetime.now(timezone.utc) - STALE_PROCESSING_TIMEOUT - timedelta(minutes=1)
    state3, _, ts3 = await claim_capture_for_processing(cap_id, session_factory=factory)
    assert state3 == "claimed"
    assert ts3 is not None and ts3 > ts1


@pytest.mark.asyncio
async def test_enqueue_dispatches_to_qstash_when_mode_is_qstash() -> None:
    settings = get_settings()
    cap_id = uuid.uuid4()
    mock_publish = AsyncMock(return_value=SimpleNamespace(message_id="msg_123"))
    mock_qstash_cls = lambda token: SimpleNamespace(message=SimpleNamespace(publish_json=mock_publish))

    with (
        patch.object(settings, "JOB_EXECUTION_MODE", "qstash"),
        patch.object(settings, "QSTASH_TOKEN", "qstash_test_token"),
        patch.object(settings, "QSTASH_WORKER_BASE_URL", "https://api.lens.example"),
        patch("qstash.AsyncQStash", side_effect=mock_qstash_cls),
    ):
        ok = await enqueue_url_ingest_job(cap_id)
    assert ok is True
    mock_publish.assert_awaited_once()
    call_kwargs = mock_publish.call_args.kwargs
    assert call_kwargs["url"] == "https://api.lens.example/internal/jobs/process"
    assert call_kwargs["body"] == {"job_type": "capture.url_ingest", "capture_id": str(cap_id)}


def test_qstash_production_config_validation() -> None:
    base = {
        "APP_ENV": "production",
        "JWT_SECRET": "a" * 32 + "-valid-prod-jwt-secret",
        "DATABASE_URL": "postgresql+asyncpg://prod_user:strong_prod_pw@db.internal:5432/lens_prod",
        "REDIS_URL": "rediss://redis.internal:6379/0",
        "S3_ENDPOINT": "https://s3.us-east-1.amazonaws.com",
        "S3_ACCESS_KEY": "AKIA_PROD_ACCESS_KEY",
        "S3_SECRET_KEY": "prod_s3_secret_key_value",
        "S3_BUCKET": "lens-prod-media",
        "CORS_ORIGINS": ["https://app.lens.example"],
        "FRONTEND_URL": "https://app.lens.example",
        "JOB_EXECUTION_MODE": "qstash",
    }
    with pytest.raises(ValidationError):
        Settings(**base)

    valid = Settings(
        **base,
        QSTASH_TOKEN="qstash_real_token_value",
        QSTASH_CURRENT_SIGNING_KEY="sig_current_real_value",
        QSTASH_NEXT_SIGNING_KEY="sig_next_real_value",
        QSTASH_WORKER_BASE_URL="https://api.lens.example",
    )
    assert valid.JOB_EXECUTION_MODE == "qstash"


def test_job_execution_mode_normalized_and_secret_hidden_in_errors() -> None:
    s = Settings(APP_ENV="development", JOB_EXECUTION_MODE="  QSTASH  ")
    assert s.JOB_EXECUTION_MODE == "qstash"

    short_sentinel = "short-sentinel-secret-value-123"
    with pytest.raises(ValidationError) as exc_info:
        Settings(
            APP_ENV="production",
            JWT_SECRET=short_sentinel,
            DATABASE_URL="postgresql+asyncpg://prod_user:strong_prod_pw@db.internal:5432/lens_prod",
            REDIS_URL="rediss://redis.internal:6379/0",
            S3_ENDPOINT="https://s3.us-east-1.amazonaws.com",
            S3_ACCESS_KEY="AKIA_PROD_ACCESS_KEY",
            S3_SECRET_KEY="prod_s3_secret_key_value",
            S3_BUCKET="lens-prod-media",
            CORS_ORIGINS=["https://app.lens.example"],
            FRONTEND_URL="https://app.lens.example",
        )
    assert short_sentinel not in str(exc_info.value)


@pytest.mark.asyncio
async def test_uncertain_qstash_dispatch_raises_uncertain_error() -> None:
    from app.queue.job import UncertainDispatchError

    settings = get_settings()
    cap_id = uuid.uuid4()
    mock_publish = AsyncMock(side_effect=httpx.ReadTimeout("timed out after accept"))
    mock_qstash_cls = lambda token: SimpleNamespace(message=SimpleNamespace(publish_json=mock_publish))

    with (
        patch.object(settings, "JOB_EXECUTION_MODE", "qstash"),
        patch.object(settings, "QSTASH_TOKEN", "qstash_test_token"),
        patch.object(settings, "QSTASH_WORKER_BASE_URL", "https://api.lens.example"),
        patch("qstash.AsyncQStash", side_effect=mock_qstash_cls),
    ):
        with pytest.raises(UncertainDispatchError):
            await enqueue_url_ingest_job(cap_id)
