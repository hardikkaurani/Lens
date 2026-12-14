# LENS — STAGE 20.4C: EVENT-DRIVEN QSTASH WORKER EXECUTION REPORT

**Starting Branch & HEAD:** `feat/stage-20-4b-deployment-readiness` @ `3149bcc9d63d4b1f3cbb155488da628ce9c41e87`  
**Active Branch:** `feat/stage-20-4c-event-driven-worker`  
**Date:** 2026-12-14  
**Status:** COMPLETE — All Unit, QStash, Live Infrastructure, Web, and Docker Build/Runtime Checks Passed

---

## 1. Architecture Before & After
- **Before (`JOB_EXECUTION_MODE="redis"`):** API `LPUSH`es jobs to Redis lists (`lens:jobs:*`), requiring a 24/7 persistent polling worker (`services/worker/worker/main.py`).
- **After (`JOB_EXECUTION_MODE="redis" | "qstash"`):**
  - `"redis"` remains the default for local Docker Compose and self-hosted persistent workers (`services/worker` untouched).
  - `"qstash"` dispatches minimal job identifiers (`{"job_type", "capture_id" | "connection_id"}`) via `qstash.AsyncQStash.message.publish_json()` to `{QSTASH_WORKER_BASE_URL}/internal/jobs/process`.

## 2. QStash Integration, Security & Idempotency
- **Signature Verification (`services/api/app/queue/internal_router.py`):** `POST /internal/jobs/process` verifies `Upstash-Signature` JWT using the official `qstash.Receiver(current_signing_key, next_signing_key).verify(...)`. Missing/invalid signatures fail closed with HTTP `401`.
- **Atomic DB Claim & Stuck Job Recovery (`claim_capture_for_processing`):**
  - Verifies capture exists (`missing` -> `200 abandoned_missing`), has tenant `user_id` (`unowned` -> `200 abandoned_unowned`), and is not already `COMPLETED` (`200 already_completed`).
  - Atomically updates `processing_status = PROCESSING` only when `PENDING` or when `PROCESSING` and `updated_at < now - 15 minutes` (`STALE_PROCESSING_TIMEOUT`).
  - Concurrent duplicate deliveries return HTTP `409 Conflict`.
- **Transient vs. Permanent Failure Classification:**
  - Transient errors (`TimeoutError`, `ConnectionError`, `OSError`) return HTTP `503` so QStash retries with exponential backoff.
  - Permanent errors (`process_*` returning `False` with `FAILED` persisted) return HTTP `200 {"status": "failed_permanent"}` to stop retries.
- **Render `PORT` Support (`services/api/Dockerfile`):** Updated `CMD` and `HEALTHCHECK` to bind `0.0.0.0:${PORT:-8000}` and installed `services/worker/requirements.txt` + `services/worker/worker` into the API image so `worker.processor` runs without code duplication.

## 3. Environment Variables Added (`services/api/app/core/config.py`)
- `JOB_EXECUTION_MODE`: `"redis"` (default) or `"qstash"`
- `QSTASH_TOKEN`: Upstash QStash publish token (required in production when `JOB_EXECUTION_MODE="qstash"`)
- `QSTASH_CURRENT_SIGNING_KEY`: Current QStash signing key (required in production when `qstash`)
- `QSTASH_NEXT_SIGNING_KEY`: Next QStash signing key (required in production when `qstash`)
- `QSTASH_WORKER_BASE_URL`: HTTPS base URL of the API service (required `https://`, no `localhost` in production when `qstash`)

## 4. Complete Test, Docker & Runtime Results
- **PASS:**
  - `services\api\.venv\Scripts\python -m pytest services/api/tests/test_qstash_worker.py -v`: Exit `0` — **9 passed** (`1.41s`)
  - `services\api\.venv\Scripts\python -m pytest services/api/tests --ignore=services/api/tests/integration -q`: Exit `0` — **100 passed, 4 warnings** (`28.44s`, includes `test_production_config.py` 12/12)
  - `services\api\.venv\Scripts\python -m pytest services/api/tests/integration -v`: Exit `0` — **3 passed** (`1.15s`: PostgreSQL + `pgvector`, Redis PING/SET/GET/TTL, MinIO upload/download/delete)
  - `npm --prefix apps/web test`: Exit `0` — **191 passed (10 test files)** (`22.79s`)
  - `docker build -f services/api/Dockerfile -t lens-api:local .`: Exit `0` (`ad0f9b0d9895`, **356MB**, `uid=100(lensuser)`)
  - `docker build -f services/worker/Dockerfile -t lens-worker:local .`: Exit `0` (`52526752b326`, **355MB**, `uid=100(lensuser)`)
  - API container with `PORT=18000`: `GET http://127.0.0.1:18000/health` returned HTTP `200 OK` (`{"status":"ok","api":"ok","database":"ok","redis":"ok"}`)
  - Worker container (`python -m worker.main --once`): Exit `0`, connected to Redis & PostgreSQL, shut down cleanly
  - `git diff --check`: Exit `0`
- **FAIL:** None (`0`).
- **NOT RUN:** Live end-to-end Upstash QStash cloud delivery (no live QStash cloud token provisioned in this local stage).

## 5. Free-Tier Assumptions & Limitations
- QStash Free allows up to 1,000 messages/day and 15-minute max HTTP response duration (`UNVERIFIED` future quota changes).
- Render Free Web Services sleep after inactivity; QStash HTTP delivery wakes the service on demand, though cold start + ingestion must finish within the host's HTTP request timeout.
