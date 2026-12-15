"""Phase 1.2 Financial Safety Hardening Tests: Lua-backed Quotas, Idempotency, Rate Limits, and Kill Switch."""

import asyncio
from unittest.mock import patch
import uuid

from fastapi import HTTPException
import pytest

from app.core.config import get_settings
from app.core.quotas import (
    _LUA_DAILY_BUDGET_RELEASE,
    _LUA_DAILY_BUDGET_RESERVE,
    _LUA_RATE_LIMIT,
    _LUA_RELEASE,
    _LUA_RESERVE,
    _LUA_SETTLE,
    check_rate_limit,
    enforce_ingestion_enabled,
    release_capture_quota,
    release_daily_ingestion_budget,
    release_storage_quota,
    reserve_capture_quota,
    reserve_daily_ingestion_budget,
    reserve_storage_quota,
    settle_storage_quota,
)


class _LuaEmulatingRedis:
    """In-memory Redis emulator executing the exact Lua script semantics."""

    def __init__(self) -> None:
        self.counters: dict[str, int] = {}
        self.hashes: dict[str, dict[str, str]] = {}

    async def eval(self, script: str, numkeys: int, *args):
        keys = args[:numkeys]
        argv = args[numkeys:]
        if script == _LUA_RESERVE:
            c_key, r_key = keys
            amt, lim = int(argv[0]), int(argv[1])
            seed = int(argv[4]) if len(argv) > 4 else 0
            st = self.hashes.get(r_key, {}).get("status")
            if st in ("reserved", "settled"):
                return [1, self.counters.get(c_key, 0), 0]
            if c_key not in self.counters and seed > 0:
                self.counters[c_key] = seed
            cur = self.counters.get(c_key, 0)
            if cur + amt > lim:
                return [0, cur, 0]
            self.counters[c_key] = cur + amt
            self.hashes[r_key] = {"status": "reserved", "amount": str(amt), "key": c_key}
            return [1, self.counters[c_key], 1]

        if script == _LUA_RELEASE:
            c_key, r_key = keys
            h = self.hashes.get(r_key, {})
            if h.get("status") != "reserved":
                return 0
            amt = int(h.get("amount", "0"))
            h["status"] = "released"
            if amt > 0:
                self.counters[c_key] = max(0, self.counters.get(c_key, 0) - amt)
            return 1

        if script == _LUA_SETTLE:
            c_key, r_key = keys
            actual = int(argv[0])
            h = self.hashes.get(r_key, {})
            if h.get("status") != "reserved":
                return 0
            reserved = int(h.get("amount", "0"))
            delta = actual - reserved
            self.counters[c_key] = max(0, self.counters.get(c_key, 0) + delta)
            h["status"] = "settled"
            h["amount"] = str(actual)
            return 1

        if script == _LUA_RATE_LIMIT:
            r_key = keys[0]
            lim = int(argv[0])
            self.counters[r_key] = self.counters.get(r_key, 0) + 1
            return 1 if self.counters[r_key] <= lim else 0

        if script == _LUA_DAILY_BUDGET_RESERVE:
            u_key, g_key, r_key = keys
            u_lim, g_lim = int(argv[0]), int(argv[1])
            if self.hashes.get(r_key, {}).get("status") in ("reserved", "settled"):
                return [1, 0]
            u_cur = self.counters.get(u_key, 0)
            g_cur = self.counters.get(g_key, 0)
            if u_cur + 1 > u_lim:
                return [0, 1]
            if g_cur + 1 > g_lim:
                return [0, 2]
            self.counters[u_key] = u_cur + 1
            self.counters[g_key] = g_cur + 1
            self.hashes[r_key] = {"status": "reserved", "user_key": u_key, "global_key": g_key}
            return [1, 0]

        if script == _LUA_DAILY_BUDGET_RELEASE:
            r_key = keys[0]
            h = self.hashes.get(r_key, {})
            if h.get("status") != "reserved":
                return 0
            u_key = h.get("user_key")
            g_key = h.get("global_key")
            h["status"] = "released"
            if u_key:
                self.counters[u_key] = max(0, self.counters.get(u_key, 0) - 1)
            if g_key:
                self.counters[g_key] = max(0, self.counters.get(g_key, 0) - 1)
            return 1

        raise ValueError("Unknown Lua script")


@pytest.mark.asyncio
async def test_storage_quota_exact_boundary_and_one_byte_over() -> None:
    redis = _LuaEmulatingRedis()
    uid = uuid.uuid4()
    limit = 1000
    with patch("app.core.quotas.get_redis_client", return_value=redis):
        res_id = await reserve_storage_quota(uid, 1000, max_bytes=limit)
        assert res_id is not None
        with pytest.raises(HTTPException) as exc_info:
            await reserve_storage_quota(uid, 1, max_bytes=limit)
        assert exc_info.value.status_code == 413
        assert redis.counters[f"lens:quota:storage:{uid}"] == 1000


@pytest.mark.asyncio
async def test_concurrent_storage_reservations_never_exceed_quota() -> None:
    redis = _LuaEmulatingRedis()
    uid = uuid.uuid4()
    limit = 100
    with patch("app.core.quotas.get_redis_client", return_value=redis):
        results = await asyncio.gather(
            *[reserve_storage_quota(uid, 60, max_bytes=limit) for _ in range(5)],
            return_exceptions=True,
        )
    successes = [r for r in results if isinstance(r, str)]
    failures = [r for r in results if isinstance(r, HTTPException)]
    assert len(successes) == 1
    assert len(failures) == 4
    assert redis.counters[f"lens:quota:storage:{uid}"] == 60


@pytest.mark.asyncio
async def test_idempotent_duplicate_release_and_duplicate_settlement() -> None:
    redis = _LuaEmulatingRedis()
    uid = uuid.uuid4()
    with patch("app.core.quotas.get_redis_client", return_value=redis):
        res_id = await reserve_storage_quota(uid, 500, max_bytes=1000)
        assert await settle_storage_quota(uid, res_id, 420) is True
        # Duplicate settlement is a no-op
        assert await settle_storage_quota(uid, res_id, 100) is False
        assert redis.counters[f"lens:quota:storage:{uid}"] == 420

        # Releasing an already-settled reservation is a no-op
        assert await release_storage_quota(uid, res_id) is False
        assert redis.counters[f"lens:quota:storage:{uid}"] == 420

        # Duplicate release of a reserved (unsettled) reservation only decrements once
        res_id2 = await reserve_storage_quota(uid, 200, max_bytes=1000)
        assert await release_storage_quota(uid, res_id2) is True
        assert await release_storage_quota(uid, res_id2) is False
        assert redis.counters[f"lens:quota:storage:{uid}"] == 420

        # Releasing None or unknown reservation never goes negative
        assert await release_storage_quota(uid, None) is False
        assert await release_storage_quota(uid, "nonexistent") is False


@pytest.mark.asyncio
async def test_capture_quota_concurrency_and_cross_tenant_isolation() -> None:
    redis = _LuaEmulatingRedis()
    user_a = uuid.uuid4()
    user_b = uuid.uuid4()
    with patch("app.core.quotas.get_redis_client", return_value=redis):
        res_a = await asyncio.gather(
            *[reserve_capture_quota(user_a, max_captures=2) for _ in range(4)],
            return_exceptions=True,
        )
        assert sum(1 for r in res_a if isinstance(r, str)) == 2
        assert await reserve_capture_quota(user_b, max_captures=2) is not None


@pytest.mark.asyncio
async def test_rate_limit_boundary() -> None:
    redis = _LuaEmulatingRedis()
    uid = uuid.uuid4()
    with patch("app.core.quotas.get_redis_client", return_value=redis):
        for _ in range(3):
            await check_rate_limit(uid, limit_per_minute=3, fail_closed=True)
        with pytest.raises(HTTPException) as exc_info:
            await check_rate_limit(uid, limit_per_minute=3, fail_closed=True)
        assert exc_info.value.status_code == 429


@pytest.mark.asyncio
async def test_daily_user_ingestion_and_global_dispatch_budgets() -> None:
    redis = _LuaEmulatingRedis()
    user_a = uuid.uuid4()
    user_b = uuid.uuid4()
    with patch("app.core.quotas.get_redis_client", return_value=redis):
        assert await reserve_daily_ingestion_budget(user_a, max_user_daily=2, max_global_daily=3) is not None
        assert await reserve_daily_ingestion_budget(user_a, max_user_daily=2, max_global_daily=3) is not None
        with pytest.raises(HTTPException) as exc_user:
            await reserve_daily_ingestion_budget(user_a, max_user_daily=2, max_global_daily=3)
        assert exc_user.value.status_code == 429

        res_b = await reserve_daily_ingestion_budget(user_b, max_user_daily=2, max_global_daily=3)
        assert res_b is not None
        with pytest.raises(HTTPException) as exc_global:
            await reserve_daily_ingestion_budget(user_b, max_user_daily=2, max_global_daily=3)
        assert exc_global.value.status_code == 503

        assert await release_daily_ingestion_budget(user_b, res_b) is True
        # Duplicate release is idempotent
        assert await release_daily_ingestion_budget(user_b, res_b) is False
        assert await reserve_daily_ingestion_budget(user_b, max_user_daily=2, max_global_daily=3) is not None


@pytest.mark.asyncio
async def test_emergency_kill_switch_and_redis_unavailable_fail_closed() -> None:
    settings = get_settings()
    with patch.object(settings, "DISABLE_INGESTION", True):
        with pytest.raises(HTTPException) as exc_kill:
            enforce_ingestion_enabled()
        assert exc_kill.value.status_code == 503

    uid = uuid.uuid4()
    with patch("app.core.quotas.get_redis_client", side_effect=ConnectionError("Redis down")):
        with pytest.raises(HTTPException) as exc_rl:
            await check_rate_limit(uid, fail_closed=True)
        assert exc_rl.value.status_code == 503
        await check_rate_limit(uid, fail_closed=False)


@pytest.mark.asyncio
async def test_upload_endpoint_lifecycle_and_failure_rollbacks() -> None:
    """Task C: Test actual POST /captures/upload route for success, storage failure, DB failure, and delete failure."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    import httpx
    from app.core.auth import get_current_user
    from app.db.session import get_db
    from app.main import app
    from app.storage import get_storage_client

    redis = _LuaEmulatingRedis()
    test_user = SimpleNamespace(id=uuid.uuid4(), email="upload_test@example.com", is_active=True)

    class _FakeDB:
        def __init__(self, fail_commit: bool = False):
            self.fail_commit = fail_commit
            self.items = []

        def begin(self):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def add(self, obj):
            self.items.append(obj)

        async def flush(self):
            if self.fail_commit:
                raise RuntimeError("DB flush failed")

        async def execute(self, stmt):
            res = MagicMock()
            res.scalar_one.return_value = self.items[0]
            return res

    fake_storage = MagicMock()
    fake_storage.default_bucket = "lens-media"
    fake_storage.generate_secure_object_key.return_value = f"captures/{test_user.id}/test.pdf"

    pdf_bytes = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF"
    prev_overrides = dict(app.dependency_overrides)
    try:
        app.dependency_overrides[get_current_user] = lambda: test_user
        app.dependency_overrides[get_storage_client] = lambda: fake_storage

        with (
            patch("app.core.quotas.get_redis_client", return_value=redis),
            patch("app.captures.router.enqueue_file_ingest_job", new=AsyncMock(return_value=True)),
        ):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. Storage upload failure releases all reservations
                app.dependency_overrides[get_db] = lambda: _FakeDB()
                fake_storage.put_object.side_effect = RuntimeError("S3 down")
                r_s3 = await client.post("/captures/upload", files={"file": ("doc.pdf", pdf_bytes, "application/pdf")})
                assert r_s3.status_code == 500
                assert redis.counters.get(f"lens:quota:storage:{test_user.id}", 0) == 0
                assert redis.counters.get(f"lens:quota:captures:{test_user.id}", 0) == 0

                # 2. DB failure + successful delete_object releases storage reservation
                fake_storage.put_object.side_effect = None
                fake_storage.delete_object.side_effect = None
                app.dependency_overrides[get_db] = lambda: _FakeDB(fail_commit=True)
                r_db = await client.post("/captures/upload", files={"file": ("doc.pdf", pdf_bytes, "application/pdf")})
                assert r_db.status_code == 500
                fake_storage.delete_object.assert_called_once()
                assert redis.counters.get(f"lens:quota:storage:{test_user.id}", 0) == 0

                # 3. DB failure + delete_object returns False keeps storage reservation (no undercounting)
                fake_storage.delete_object.return_value = False
                fake_storage.delete_object.side_effect = None
                r_del_false = await client.post("/captures/upload", files={"file": ("doc.pdf", pdf_bytes, "application/pdf")})
                assert r_del_false.status_code == 500
                assert redis.counters.get(f"lens:quota:storage:{test_user.id}", 0) == len(pdf_bytes)

                # 4. DB failure + delete_object raises keeps storage reservation
                fake_storage.delete_object.side_effect = RuntimeError("Delete failed")
                r_del = await client.post("/captures/upload", files={"file": ("doc.pdf", pdf_bytes, "application/pdf")})
                assert r_del.status_code == 500
                assert redis.counters.get(f"lens:quota:storage:{test_user.id}", 0) == len(pdf_bytes) * 2
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prev_overrides)


@pytest.mark.asyncio
async def test_atomic_seed_separate_rate_limit_namespaces_and_uncertain_redis_dispatch() -> None:
    from unittest.mock import AsyncMock
    from app.queue.job import UncertainDispatchError, enqueue_url_ingest_job

    redis = _LuaEmulatingRedis()
    uid = uuid.uuid4()
    with patch("app.core.quotas.get_redis_client", return_value=redis):
        # Atomic initial_seed on cold counter
        res_id = await reserve_storage_quota(uid, 10, max_bytes=100, initial_seed=80)
        assert res_id is not None
        assert redis.counters[f"lens:quota:storage:{uid}"] == 90

        # Separate namespaces do not collide
        await check_rate_limit(uid, namespace="api", limit_per_minute=1)
        await check_rate_limit(uid, namespace="github_sync", limit_per_minute=1)

    # Uncertain Redis LPUSH outcome raises UncertainDispatchError
    mock_redis = AsyncMock()
    mock_redis.lpush.side_effect = TimeoutError("Redis socket timeout after write")
    with pytest.raises(UncertainDispatchError):
        await enqueue_url_ingest_job(uuid.uuid4(), client=mock_redis)
