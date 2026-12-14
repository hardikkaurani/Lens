FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY services/api/requirements.txt ./requirements.txt
COPY services/worker/requirements.txt ./worker-requirements.txt
RUN pip install --upgrade pip && \
    pip install -r requirements.txt && \
    pip install -r worker-requirements.txt


FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH="/app/services/api:/app/services/worker" \
    API_HOST="0.0.0.0" \
    API_PORT="8000"

RUN addgroup --system lens && adduser --system --ingroup lens lensuser

WORKDIR /app/services/api

COPY --from=builder /opt/venv /opt/venv
COPY services/api/app ./app
COPY services/api/alembic ./alembic
COPY services/api/alembic.ini ./alembic.ini
COPY services/worker/worker /app/services/worker/worker

RUN chown -R lensuser:lens /app
USER lensuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; port = os.environ.get('PORT', '8000'); urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=3)" || exit 1

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
