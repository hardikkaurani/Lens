"""Internal QStash webhook endpoint for event-driven background job execution (Stage 20.4C)."""

from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import sys
from typing import Literal, Optional
import uuid

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field
from qstash import Receiver
from sqlalchemy import select, update

from app.core.config import get_settings
from app.db.models import Capture, ProcessingStatus
from app.db.session import AsyncSessionLocal

# Ensure services/worker is importable for shared ingestion processors
_worker_root = str(Path(__file__).resolve().parents[3] / "worker")
if _worker_root not in sys.path:
    sys.path.insert(0, _worker_root)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/internal/jobs", tags=["internal-jobs"])

# Jobs stuck in PROCESSING longer than this window are eligible for recovery claim
STALE_PROCESSING_TIMEOUT = timedelta(minutes=15)


class InternalJobPayload(BaseModel):
    """Strict payload schema for QStash-delivered internal jobs."""

    job_type: Literal[
        "capture.url_ingest",
        "capture.file_ingest",
        "github.repositories_sync",
        "github.activities_sync",
    ]
    capture_id: Optional[uuid.UUID] = None
    connection_id: Optional[uuid.UUID] = None
    repository_ids: Optional[list[uuid.UUID]] = Field(default=None)


def verify_qstash_signature(signature: Optional[str], raw_body: str, request_url: str) -> None:
    """Verify Upstash-Signature JWT using the official qstash.Receiver SDK."""
    if not signature or not signature.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Upstash-Signature header.",
        )

    settings = get_settings()
    current_key = (settings.QSTASH_CURRENT_SIGNING_KEY or "").strip()
    next_key = (settings.QSTASH_NEXT_SIGNING_KEY or "").strip()
    if not current_key or not next_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="QStash signing keys are not configured.",
        )

    receiver = Receiver(current_signing_key=current_key, next_signing_key=next_key)
    verify_url = (
        f"{settings.QSTASH_WORKER_BASE_URL.strip().rstrip('/')}/internal/jobs/process"
        if settings.QSTASH_WORKER_BASE_URL
        else request_url
    )
    try:
        receiver.verify(signature=signature, body=raw_body, url=verify_url)
    except Exception as exc:
        logger.warning("Rejected invalid QStash signature: %s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid QStash signature.",
        ) from exc


async def claim_capture_for_processing(
    capture_id: uuid.UUID,
    session_factory=AsyncSessionLocal,
) -> tuple[str, Optional[uuid.UUID], Optional[datetime]]:
    """Atomically claim a capture for processing, recovering stale PROCESSING jobs.

    Returns (claim_state, user_id, claim_timestamp) where claim_state is one of:
    - 'claimed'
    - 'missing'
    - 'unowned'
    - 'already_completed'
    - 'already_processing'
    """
    now = datetime.now(timezone.utc)
    stale_cutoff = now - STALE_PROCESSING_TIMEOUT

    async with session_factory() as session:
        async with session.begin():
            res = await session.execute(select(Capture).where(Capture.id == capture_id))
            capture = res.scalar_one_or_none()
            if capture is None:
                return ("missing", None, None)
            if not getattr(capture, "user_id", None):
                return ("unowned", None, None)
            if capture.processing_status == ProcessingStatus.COMPLETED:
                return ("already_completed", capture.user_id, None)

            upd = await session.execute(
                update(Capture)
                .where(
                    Capture.id == capture_id,
                    (Capture.processing_status == ProcessingStatus.PENDING)
                    | (
                        (Capture.processing_status == ProcessingStatus.PROCESSING)
                        & (Capture.updated_at < stale_cutoff)
                    ),
                )
                .values(processing_status=ProcessingStatus.PROCESSING, updated_at=now)
            )
            if getattr(upd, "rowcount", 0) == 0:
                return ("already_processing", capture.user_id, None)
            return ("claimed", capture.user_id, now)


@router.post("/process", status_code=status.HTTP_200_OK)
async def process_internal_job(request: Request) -> dict[str, str]:
    """Authenticated internal endpoint invoked by Upstash QStash."""
    raw_bytes = await request.body()
    raw_body = raw_bytes.decode("utf-8")
    verify_qstash_signature(
        signature=request.headers.get("Upstash-Signature"),
        raw_body=raw_body,
        request_url=str(request.url),
    )

    try:
        payload = InternalJobPayload.model_validate_json(raw_body)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Malformed internal job payload.",
        ) from exc

    from worker.processor import (
        TRANSIENT_PROCESSOR_ERRORS,
        process_file_capture,
        process_github_activity_sync,
        process_github_repo_sync,
        process_url_capture,
    )

    if payload.job_type in ("capture.url_ingest", "capture.file_ingest"):
        if payload.capture_id is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="capture_id is required for capture ingestion jobs.",
            )

        claim_state, _, claim_ts = await claim_capture_for_processing(payload.capture_id)
        if claim_state == "missing":
            return {"status": "abandoned_missing"}
        if claim_state == "unowned":
            return {"status": "abandoned_unowned"}
        if claim_state == "already_completed":
            return {"status": "already_completed"}
        if claim_state == "already_processing":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Capture is currently being processed by another delivery.",
            )

        try:
            if payload.job_type == "capture.url_ingest":
                ok = await process_url_capture(
                    payload.capture_id,
                    raise_on_transient=True,
                    expected_updated_at=claim_ts,
                )
            else:
                ok = await process_file_capture(
                    payload.capture_id,
                    raise_on_transient=True,
                    expected_updated_at=claim_ts,
                )
        except TRANSIENT_PROCESSOR_ERRORS as transient_exc:
            logger.warning("Transient error processing capture %s: %s", payload.capture_id, type(transient_exc).__name__)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Transient processing failure; retry requested.",
            ) from transient_exc

        return {"status": "completed" if ok else "failed_permanent"}

    if payload.job_type in ("github.repositories_sync", "github.activities_sync"):
        if payload.connection_id is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="connection_id is required for GitHub sync jobs.",
            )
        if payload.job_type == "github.repositories_sync":
            ok = await process_github_repo_sync(payload.connection_id)
        else:
            ok = await process_github_activity_sync(
                payload.connection_id,
                repository_ids=payload.repository_ids,
            )
        return {"status": "completed" if ok else "failed"}

    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="Unsupported job_type.",
    )
