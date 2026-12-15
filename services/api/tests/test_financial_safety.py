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

    async def exists(self, key: str) -> int:
        return 1 if key in self.counters else 0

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
            res.scalar_one.return_value = self.items[0] if self.items else 0
            res.scalar.return_value = 0
            res.scalars.return_value.all.return_value = []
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


@pytest.mark.asyncio
async def test_quota_initialization_from_persisted_db_usage():
    import uuid
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from fastapi import HTTPException
    from app.core.quotas import reserve_capture_quota, reserve_storage_quota

    user_id = uuid.uuid4()
    redis = _LuaEmulatingRedis()

    # 1. Existing user at capture limit -> DB queried -> 429
    db_at_capture_limit = AsyncMock()
    db_at_capture_limit.execute.return_value = SimpleNamespace(scalar=lambda: 50)
    with patch("app.core.quotas.get_redis_client", return_value=redis):
        with pytest.raises(HTTPException) as exc:
            await reserve_capture_quota(
                user_id,
                reservation_id="cap-limit-1",
                max_captures=50,
                fail_closed=True,
                db=db_at_capture_limit,
            )
    assert exc.value.status_code == 429
    assert db_at_capture_limit.execute.await_count == 1
    assert redis.counters[f"lens:quota:captures:{user_id}"] == 50

    # 2. Redis counter already initialized -> DB NOT queried
    db_should_not_run = AsyncMock()
    with patch("app.core.quotas.get_redis_client", return_value=redis):
        with pytest.raises(HTTPException) as exc2:
            await reserve_capture_quota(
                user_id,
                reservation_id="cap-limit-2",
                max_captures=50,
                fail_closed=True,
                db=db_should_not_run,
            )
    assert exc2.value.status_code == 429
    assert db_should_not_run.execute.await_count == 0

    # 3. Existing user at storage limit -> DB queried -> 413
    storage_user = uuid.uuid4()
    db_at_storage_limit = AsyncMock()
    db_at_storage_limit.execute.return_value = SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [{"byte_size": 1000}])
    )
    with patch("app.core.quotas.get_redis_client", return_value=redis):
        with pytest.raises(HTTPException) as exc3:
            await reserve_storage_quota(
                storage_user,
                100,
                reservation_id="stor-limit-1",
                max_bytes=1050,
                fail_closed=True,
                db=db_at_storage_limit,
            )
    assert exc3.value.status_code == 413
    assert db_at_storage_limit.execute.await_count == 1
    assert redis.counters[f"lens:quota:storage:{storage_user}"] == 1000

    # 4. Empty user (0 persisted) -> allowed
    empty_user = uuid.uuid4()
    db_empty = AsyncMock()
    db_empty.execute.return_value = SimpleNamespace(scalar=lambda: 0)
    with patch("app.core.quotas.get_redis_client", return_value=redis):
        await reserve_capture_quota(
            empty_user,
            reservation_id="cap-empty-1",
            max_captures=50,
            fail_closed=True,
            db=db_empty,
        )
    assert redis.counters[f"lens:quota:captures:{empty_user}"] == 1


@pytest.mark.asyncio
async def test_quota_initialization_db_failure_fails_closed():
    import uuid
    from unittest.mock import AsyncMock
    from fastapi import HTTPException
    from app.core.quotas import reserve_capture_quota

    user_id = uuid.uuid4()
    redis = _LuaEmulatingRedis()
    db_broken = AsyncMock()
    db_broken.execute.side_effect = RuntimeError("DB connection lost")

    with patch("app.core.quotas.get_redis_client", return_value=redis):
        with pytest.raises(HTTPException) as exc:
            await reserve_capture_quota(
                user_id,
                reservation_id="cap-db-err-1",
                max_captures=50,
                fail_closed=True,
                db=db_broken,
            )
    assert exc.value.status_code == 503
    assert f"lens:quota:captures:{user_id}" not in redis.counters


@pytest.mark.asyncio
async def test_redis_py_exceptions_raise_uncertain_dispatch_error():
    import uuid
    from unittest.mock import AsyncMock
    import redis.exceptions as redis_exceptions
    from app.queue.job import (
        UncertainDispatchError,
        enqueue_file_ingest_job,
        enqueue_url_ingest_job,
    )

    for exc_cls in (redis_exceptions.TimeoutError, redis_exceptions.ConnectionError):
        mock_redis = AsyncMock()
        mock_redis.lpush.side_effect = exc_cls("redis-py network failure")

        with pytest.raises(UncertainDispatchError):
            await enqueue_url_ingest_job(uuid.uuid4(), client=mock_redis)

        with pytest.raises(UncertainDispatchError):
            await enqueue_file_ingest_job(uuid.uuid4(), client=mock_redis)


@pytest.mark.asyncio
async def test_concurrent_first_reservations_from_persisted_db_usage():
    import asyncio
    import uuid
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from fastapi import HTTPException
    from app.core.quotas import reserve_capture_quota

    user_id = uuid.uuid4()
    redis = _LuaEmulatingRedis()
    db = AsyncMock()
    db.execute.return_value = SimpleNamespace(scalar=lambda: 49)

    async def _try_reserve(res_id: str):
        return await reserve_capture_quota(
            user_id,
            reservation_id=res_id,
            max_captures=50,
            fail_closed=True,
            db=db,
        )

    with patch("app.core.quotas.get_redis_client", return_value=redis):
        results = await asyncio.gather(
            _try_reserve("conc-first-1"),
            _try_reserve("conc-first-2"),
            return_exceptions=True,
        )

    successes = [r for r in results if isinstance(r, str)]
    failures = [r for r in results if isinstance(r, HTTPException) and r.status_code == 429]
    assert len(successes) == 1
    assert len(failures) == 1
    assert redis.counters[f"lens:quota:captures:{user_id}"] == 50


@pytest.mark.asyncio
async def test_prod_text_capture_fails_closed_on_db_quota_init_error():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import httpx
    from app.core.auth import get_current_user
    from app.db.session import get_db
    from app.main import app

    redis = _LuaEmulatingRedis()
    test_user = SimpleNamespace(id=uuid.uuid4(), email="text_prod@example.com", is_active=True)
    db_broken = AsyncMock()
    db_broken.execute.side_effect = RuntimeError("DB down")

    prev_overrides = dict(app.dependency_overrides)
    try:
        app.dependency_overrides[get_current_user] = lambda: test_user
        app.dependency_overrides[get_db] = lambda: db_broken
        with (
            patch("app.core.quotas.get_redis_client", return_value=redis),
            patch("app.captures.router.get_settings", return_value=SimpleNamespace(APP_ENV="production")),
        ):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post(
                    "/captures",
                    json={"source_type": "text", "content": "hello world"},
                )
                assert resp.status_code == 503
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prev_overrides)


@pytest.mark.asyncio
async def test_persisted_storage_metadata_validation_and_aggregation():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from fastapi import HTTPException
    from app.core.quotas import _get_persisted_storage_bytes, reserve_storage_quota

    # Valid PDF metadata aggregates correctly (including 0)
    db_valid = AsyncMock()
    db_valid.execute.return_value = SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [{"byte_size": 100}, {"byte_size": 0}])
    )
    assert await _get_persisted_storage_bytes(db_valid, uuid.uuid4()) == 100

    # Non-int / bool / float / string / None / negative byte_size all fail closed (503)
    for bad_size in (1.5, True, "100", None, -1):
        redis_bad = _LuaEmulatingRedis()
        db_bad = AsyncMock()
        db_bad.execute.return_value = SimpleNamespace(
            scalars=lambda s=bad_size: SimpleNamespace(all=lambda: [{"byte_size": s}])
        )
        with patch("app.core.quotas.get_redis_client", return_value=redis_bad):
            with pytest.raises(HTTPException) as exc_bad:
                await reserve_storage_quota(
                    uuid.uuid4(),
                    100,
                    max_bytes=1000,
                    fail_closed=True,
                    db=db_bad,
                )
        assert exc_bad.value.status_code == 503

    # Missing byte_size fails closed (503)
    redis_missing = _LuaEmulatingRedis()
    db_missing = AsyncMock()
    db_missing.execute.return_value = SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [{"filename": "doc.pdf"}])
    )
    with patch("app.core.quotas.get_redis_client", return_value=redis_missing):
        with pytest.raises(HTTPException) as exc_miss:
            await reserve_storage_quota(
                uuid.uuid4(),
                100,
                max_bytes=1000,
                fail_closed=True,
                db=db_missing,
            )
    assert exc_miss.value.status_code == 503


@pytest.mark.asyncio
async def test_upload_uncertain_dispatch_keeps_daily_budget_reserved():
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    import httpx
    from app.core.auth import get_current_user
    from app.db.session import get_db
    from app.main import app
    from app.queue.job import UncertainDispatchError
    from app.storage import get_storage_client

    redis = _LuaEmulatingRedis()
    test_user = SimpleNamespace(id=uuid.uuid4(), email="uncertain_upload@example.com", is_active=True)

    class _FakeDB:
        def __init__(self):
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
            now = datetime.now(timezone.utc)
            for item in self.items:
                if getattr(item, "created_at", None) is None:
                    item.created_at = now
                if getattr(item, "updated_at", None) is None:
                    item.updated_at = now

        async def execute(self, stmt):
            res = MagicMock()
            res.scalar_one.return_value = self.items[0] if self.items else 0
            res.scalar.return_value = 0
            res.scalars.return_value.all.return_value = []
            return res

    fake_storage = MagicMock()
    fake_storage.default_bucket = "lens-media"
    fake_storage.generate_secure_object_key.return_value = f"captures/{test_user.id}/test.pdf"
    pdf_bytes = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF"
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    prev_overrides = dict(app.dependency_overrides)
    try:
        app.dependency_overrides[get_current_user] = lambda: test_user
        app.dependency_overrides[get_db] = lambda: _FakeDB()
        app.dependency_overrides[get_storage_client] = lambda: fake_storage
        with (
            patch("app.core.quotas.get_redis_client", return_value=redis),
            patch(
                "app.captures.router.enqueue_file_ingest_job",
                new=AsyncMock(side_effect=UncertainDispatchError("Redis socket timeout")),
            ),
            patch("app.captures.router.release_daily_ingestion_budget", new=AsyncMock()) as release_budget_mock,
        ):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post("/captures/upload", files={"file": ("doc.pdf", pdf_bytes, "application/pdf")})
                assert resp.status_code == 201
                assert release_budget_mock.await_count == 0
                daily_key = f"lens:quota:daily_ingest:{test_user.id}:{today}"
                assert redis.counters.get(daily_key) == 1
                assert len(redis.hashes) == 3
                assert all(h.get("status") == "reserved" for h in redis.hashes.values())
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prev_overrides)
