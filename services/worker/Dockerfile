FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY services/api/requirements.txt ./api-requirements.txt
COPY services/worker/requirements.txt ./worker-requirements.txt
RUN pip install --upgrade pip && \
    pip install -r api-requirements.txt && \
    pip install -r worker-requirements.txt


FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH="/app/services/worker:/app/services/api"

RUN addgroup --system lens && adduser --system --ingroup lens lensuser

WORKDIR /app/services/worker

COPY --from=builder /opt/venv /opt/venv
COPY services/api/app /app/services/api/app
COPY services/worker/worker ./worker

RUN chown -R lensuser:lens /app
USER lensuser

CMD ["python", "-m", "worker.main"]
