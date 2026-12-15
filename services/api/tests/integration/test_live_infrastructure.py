"""Live infrastructure integration tests (Stage 20.4A).

Verifies real connectivity and behavior against PostgreSQL + pgvector,
Redis, and MinIO / S3-compatible object storage. Fails closed when any
required service is unavailable.
"""

import io
from pathlib import Path
import sys
import uuid

_api_root = str(Path(__file__).resolve().parents[2])
if _api_root not in sys.path:
    sys.path.insert(0, _api_root)

import pytest
from minio import Minio
import redis.asyncio as aioredis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings


@pytest.mark.asyncio
async def test_live_postgres_and_pgvector() -> None:
    """Verify real PostgreSQL connection, pgvector extension, Alembic head, and vector ops."""
    settings = get_settings()
    engine = create_async_engine(settings.DATABASE_URL, echo=False)
    try:
        async with engine.connect() as conn:
            ext = (await conn.execute(text("SELECT extname FROM pg_extension WHERE extname = 'vector'"))).scalar()
            assert ext == "vector", "pgvector extension must be installed"

            alembic_ver = (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar()
            assert alembic_ver is not None and len(alembic_ver) > 0, "Alembic migration version must exist"

            tables = set((await conn.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"))).scalars().all())
            for expected in ("users", "captures", "content_chunks", "github_connections", "github_repositories", "github_activities"):
                assert expected in tables, f"Expected table {expected} missing"

            dist = (await conn.execute(text("SELECT '[1,0,0]'::vector <=> '[1,0,0]'::vector"))).scalar()
            assert dist == 0.0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_live_redis_ping_set_get_ttl() -> None:
    """Verify real Redis PING, SET/GET, TTL expiration, and cleanup."""
    settings = get_settings()
    client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
    test_key = f"lens:ci:test:{uuid.uuid4().hex}"
    try:
        assert await client.ping() is True
        await client.set(test_key, "stage-20-4a", ex=30)
        assert await client.get(test_key) == "stage-20-4a"
        ttl = await client.ttl(test_key)
        assert 0 < ttl <= 30
    finally:
        await client.delete(test_key)
        await client.aclose()


def test_live_minio_upload_download_delete() -> None:
    """Verify real MinIO S3-compatible bucket creation, upload, download, and cleanup."""
    settings = get_settings()
    endpoint = settings.S3_ENDPOINT.replace("http://", "").replace("https://", "")
    secure = settings.S3_ENDPOINT.startswith("https://")
    client = Minio(
        endpoint,
        access_key=settings.S3_ACCESS_KEY,
        secret_key=settings.S3_SECRET_KEY,
        secure=secure,
    )
    bucket = settings.S3_BUCKET
    if not client.bucket_exists(bucket):
        client.make_bucket(bucket)

    object_name = f"ci-smoke/{uuid.uuid4().hex}.txt"
    payload = b"lens-stage-20-4a-minio-verification"
    try:
        client.put_object(bucket, object_name, io.BytesIO(payload), length=len(payload))
        resp = client.get_object(bucket, object_name)
        try:
            assert resp.read() == payload
        finally:
            resp.close()
            resp.release_conn()
    finally:
        client.remove_object(bucket, object_name)


@pytest.mark.asyncio
async def test_live_redis_lua_quota_atomicity_and_idempotency() -> None:
    """Execute actual Phase 1.2 Lua scripts against real local Redis."""
    import asyncio
    from app.core.quotas import (
        _LUA_DAILY_BUDGET_RELEASE,
        _LUA_DAILY_BUDGET_RESERVE,
        _LUA_RATE_LIMIT,
        _LUA_RELEASE,
        _LUA_RESERVE,
        _LUA_SETTLE,
    )

    settings = get_settings()
    client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
    ns = uuid.uuid4().hex
    c_key = f"lens:ci:lua:counter:{ns}"
    r1_key = f"lens:ci:lua:res1:{ns}"
    r2_key = f"lens:ci:lua:res2:{ns}"
    rl_key = f"lens:ci:lua:rl:{ns}"
    u_key = f"lens:ci:lua:u:{ns}"
    g_key = f"lens:ci:lua:g:{ns}"
    b_res_key = f"lens:ci:lua:bres:{ns}"
    try:
        # 1. Atomic reservation + duplicate reservation idempotency
        res1 = await client.eval(_LUA_RESERVE, 2, c_key, r1_key, 60, 100, 60, 60)
        assert res1 == [1, 60, 1]
        res1_dup = await client.eval(_LUA_RESERVE, 2, c_key, r1_key, 60, 100, 60, 60)
        assert res1_dup == [1, 60, 0]

        # 2. Over-quota rejection leaves counter untouched
        over = await client.eval(_LUA_RESERVE, 2, c_key, r2_key, 41, 100, 60, 60)
        assert over == [0, 60, 0]

        # 3. Idempotent settle + duplicate settle is no-op
        assert await client.eval(_LUA_SETTLE, 2, c_key, r1_key, 50) == 1
        assert await client.eval(_LUA_SETTLE, 2, c_key, r1_key, 10) == 0
        assert int(await client.get(c_key)) == 50

        # 4. Duplicate release on settled/reserved + negative counter prevention
        assert await client.eval(_LUA_RELEASE, 2, c_key, r1_key) == 0
        assert await client.eval(_LUA_RELEASE, 2, c_key, "lens:ci:lua:nonexistent") == 0

        # 5. Concurrent reservations never exceed limit
        conc_keys = [f"lens:ci:lua:conc:{ns}:{i}" for i in range(5)]
        conc_res = await asyncio.gather(
            *[client.eval(_LUA_RESERVE, 2, c_key, k, 30, 100, 60, 60) for k in conc_keys]
        )
        assert sum(1 for r in conc_res if r[0] == 1) == 1
        assert int(await client.get(c_key)) == 80

        # 6. Rate limit + TTL
        assert await client.eval(_LUA_RATE_LIMIT, 1, rl_key, 2, 60) == 1
        assert await client.eval(_LUA_RATE_LIMIT, 1, rl_key, 2, 60) == 1
        assert await client.eval(_LUA_RATE_LIMIT, 1, rl_key, 2, 60) == 0
        assert 0 < await client.ttl(rl_key) <= 60

        # 7. Dual-key daily budget atomicity + idempotent release
        assert await client.eval(_LUA_DAILY_BUDGET_RESERVE, 3, u_key, g_key, b_res_key, 1, 1, 60) == [1, 0]
        assert await client.eval(_LUA_DAILY_BUDGET_RELEASE, 3, u_key, g_key, b_res_key) == 1
        assert await client.eval(_LUA_DAILY_BUDGET_RELEASE, 3, u_key, g_key, b_res_key) == 0
        assert int(await client.get(u_key)) == 0
        assert int(await client.get(g_key)) == 0
    finally:
        await client.delete(c_key, r1_key, r2_key, rl_key, u_key, g_key, b_res_key, *[f"lens:ci:lua:conc:{ns}:{i}" for i in range(5)])
        await client.aclose()
