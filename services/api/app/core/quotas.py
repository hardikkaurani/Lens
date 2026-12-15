"""Atomic per-user quotas, rate limiting, and global dispatch budgets via Redis Lua scripts."""

from datetime import datetime, timezone
import logging
from typing import Optional
import uuid

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.models import Capture, SourceMetadata, SourceType
from app.db.session import get_redis_client

logger = logging.getLogger(__name__)

# Atomic Lua: reserve amount against counter_key with explicit reservation state, atomic seed, & optional TTL
# KEYS[1] = counter_key, KEYS[2] = reservation_key
# ARGV[1] = amount, ARGV[2] = limit, ARGV[3] = counter_ttl (0 for no TTL), ARGV[4] = res_ttl, ARGV[5] = initial_seed
_LUA_RESERVE = """
local status = redis.call('HGET', KEYS[2], 'status')
if status == 'reserved' or status == 'settled' then
    local cur = tonumber(redis.call('GET', KEYS[1]) or '0')
    return {1, cur, 0}
end
if redis.call('EXISTS', KEYS[1]) == 0 and tonumber(ARGV[5] or '0') > 0 then
    redis.call('SET', KEYS[1], tonumber(ARGV[5]))
end
local cur = tonumber(redis.call('GET', KEYS[1]) or '0')
local amt = tonumber(ARGV[1])
local lim = tonumber(ARGV[2])
if cur + amt > lim then
    return {0, cur, 0}
end
local new_val = redis.call('INCRBY', KEYS[1], amt)
local c_ttl = tonumber(ARGV[3])
if c_ttl > 0 and redis.call('TTL', KEYS[1]) < 0 then
    redis.call('EXPIRE', KEYS[1], c_ttl)
end
redis.call('HSET', KEYS[2], 'status', 'reserved', 'amount', amt, 'key', KEYS[1])
redis.call('EXPIRE', KEYS[2], tonumber(ARGV[4]))
return {1, new_val, 1}
"""

# Atomic Lua: idempotent release of a reservation; never decrements below 0 or twice
# KEYS[1] = counter_key, KEYS[2] = reservation_key
_LUA_RELEASE = """
local status = redis.call('HGET', KEYS[2], 'status')
if status ~= 'reserved' then
    return 0
end
local amt = tonumber(redis.call('HGET', KEYS[2], 'amount') or '0')
redis.call('HSET', KEYS[2], 'status', 'released')
if amt > 0 then
    local new_val = redis.call('DECRBY', KEYS[1], amt)
    if new_val < 0 then
        redis.call('SET', KEYS[1], 0)
    end
end
return 1
"""

# Atomic Lua: idempotent settlement of reserved amount to actual_amount
# KEYS[1] = counter_key, KEYS[2] = reservation_key
# ARGV[1] = actual_amount
_LUA_SETTLE = """
local status = redis.call('HGET', KEYS[2], 'status')
if status ~= 'reserved' then
    return 0
end
local reserved = tonumber(redis.call('HGET', KEYS[2], 'amount') or '0')
local actual = tonumber(ARGV[1])
local delta = actual - reserved
if delta ~= 0 then
    local new_val = redis.call('INCRBY', KEYS[1], delta)
    if new_val < 0 then
        redis.call('SET', KEYS[1], 0)
    end
end
redis.call('HSET', KEYS[2], 'status', 'settled', 'amount', actual)
return 1
"""

# Atomic Lua: sliding-bucket rate limit with atomic EXPIRE
# KEYS[1] = rate_key, ARGV[1] = limit, ARGV[2] = ttl_seconds
_LUA_RATE_LIMIT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]))
end
if count > tonumber(ARGV[1]) then
    return 0
end
return 1
"""

# Atomic Lua: dual-key daily user + global dispatch budget reservation
# KEYS[1] = user_key, KEYS[2] = global_key, KEYS[3] = reservation_key
# ARGV[1] = user_limit, ARGV[2] = global_limit, ARGV[3] = ttl_seconds
_LUA_DAILY_BUDGET_RESERVE = """
local status = redis.call('HGET', KEYS[3], 'status')
if status == 'reserved' or status == 'settled' then
    return {1, 0}
end
local u_cur = tonumber(redis.call('GET', KEYS[1]) or '0')
local g_cur = tonumber(redis.call('GET', KEYS[2]) or '0')
if u_cur + 1 > tonumber(ARGV[1]) then
    return {0, 1}
end
if g_cur + 1 > tonumber(ARGV[2]) then
    return {0, 2}
end
local u_new = redis.call('INCR', KEYS[1])
if u_new == 1 then redis.call('EXPIRE', KEYS[1], tonumber(ARGV[3])) end
local g_new = redis.call('INCR', KEYS[2])
if g_new == 1 then redis.call('EXPIRE', KEYS[2], tonumber(ARGV[3])) end
redis.call('HSET', KEYS[3], 'status', 'reserved', 'user_key', KEYS[1], 'global_key', KEYS[2])
redis.call('EXPIRE', KEYS[3], tonumber(ARGV[3]))
return {1, 0}
"""

# Atomic Lua: idempotent release of dual-key daily budget reservation using stored original UTC-day keys
# KEYS[1] = reservation_key
_LUA_DAILY_BUDGET_RELEASE = """
local status = redis.call('HGET', KEYS[1], 'status')
if status ~= 'reserved' then
    return 0
end
local u_key = redis.call('HGET', KEYS[1], 'user_key')
local g_key = redis.call('HGET', KEYS[1], 'global_key')
redis.call('HSET', KEYS[1], 'status', 'released')
if u_key and redis.call('DECR', u_key) < 0 then redis.call('SET', u_key, 0) end
if g_key and redis.call('DECR', g_key) < 0 then redis.call('SET', g_key, 0) end
return 1
"""


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _minute_bucket() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")


async def check_rate_limit(
    user_id: uuid.UUID,
    *,
    namespace: str = "api",
    fail_closed: bool = False,
    limit_per_minute: Optional[int] = None,
) -> None:
    """Enforce per-user per-minute API rate limit using atomic Redis Lua script."""
    settings = get_settings()
    limit = limit_per_minute if limit_per_minute is not None else settings.API_RATE_LIMIT_PER_MINUTE
    key = f"lens:ratelimit:{namespace}:{user_id}:{_minute_bucket()}"
    try:
        redis = get_redis_client()
        allowed = await redis.eval(_LUA_RATE_LIMIT, 1, key, limit, 60)
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded. Please retry after a minute.",
            )
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Rate-limit Redis check failed for user %s: %s", user_id, type(exc).__name__)
        if fail_closed:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Rate-limiting service unavailable; request temporarily blocked.",
            ) from exc


async def _get_persisted_capture_count(db: AsyncSession, user_id: uuid.UUID) -> int:
    res = await db.execute(select(func.count(Capture.id)).where(Capture.user_id == user_id))
    return int(res.scalar() or 0)


async def _get_persisted_storage_bytes(db: AsyncSession, user_id: uuid.UUID) -> int:
    res = await db.execute(
        select(SourceMetadata.payload)
        .join(Capture, Capture.id == SourceMetadata.capture_id)
        .where(Capture.user_id == user_id, Capture.source_type == SourceType.PDF)
    )
    total = 0
    for payload in res.scalars().all():
        if not isinstance(payload, dict) or "byte_size" not in payload:
            raise ValueError("Missing byte_size in persisted PDF SourceMetadata")
        size = payload["byte_size"]
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ValueError("Invalid byte_size in persisted PDF SourceMetadata")
        total += size
    return total


async def reserve_storage_quota(
    user_id: uuid.UUID,
    bytes_needed: int,
    *,
    db: Optional[AsyncSession] = None,
    reservation_id: Optional[str] = None,
    max_bytes: Optional[int] = None,
    initial_seed: int = 0,
    fail_closed: bool = True,
) -> Optional[str]:
    """Atomically reserve storage bytes for a user; returns reservation_id."""
    settings = get_settings()
    limit = max_bytes if max_bytes is not None else settings.MAX_USER_STORAGE_BYTES
    res_id = reservation_id or f"st:{user_id}:{uuid.uuid4().hex}"
    counter_key = f"lens:quota:storage:{user_id}"
    res_key = f"lens:res:{res_id}"
    try:
        redis = get_redis_client()
        seed = initial_seed
        if db is not None and seed == 0 and not await redis.exists(counter_key):
            seed = await _get_persisted_storage_bytes(db, user_id)
        result = await redis.eval(_LUA_RESERVE, 2, counter_key, res_key, bytes_needed, limit, 0, 86400, seed)
        if not result[0]:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=f"Storage quota exceeded (limit: {limit} bytes).",
            )
        return res_id
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Storage quota Redis check failed for user %s: %s", user_id, type(exc).__name__)
        if fail_closed:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Quota service unavailable; upload blocked.",
            ) from exc
        return None


async def settle_storage_quota(
    user_id: uuid.UUID,
    reservation_id: Optional[str],
    actual_bytes: int,
) -> bool:
    """Idempotently settle reserved storage bytes to actual uploaded size."""
    if not reservation_id:
        return False
    counter_key = f"lens:quota:storage:{user_id}"
    res_key = f"lens:res:{reservation_id}"
    try:
        redis = get_redis_client()
        res = await redis.eval(_LUA_SETTLE, 2, counter_key, res_key, actual_bytes)
        return bool(res)
    except Exception as exc:
        logger.warning("Failed to settle storage quota for user %s: %s", user_id, type(exc).__name__)
        return False


async def release_storage_quota(user_id: uuid.UUID, reservation_id: Optional[str]) -> bool:
    """Idempotently release reserved storage bytes."""
    if not reservation_id:
        return False
    counter_key = f"lens:quota:storage:{user_id}"
    res_key = f"lens:res:{reservation_id}"
    try:
        redis = get_redis_client()
        res = await redis.eval(_LUA_RELEASE, 2, counter_key, res_key)
        return bool(res)
    except Exception as exc:
        logger.warning("Failed to release storage quota for user %s: %s", user_id, type(exc).__name__)
        return False


async def reserve_capture_quota(
    user_id: uuid.UUID,
    *,
    db: Optional[AsyncSession] = None,
    reservation_id: Optional[str] = None,
    max_captures: Optional[int] = None,
    initial_seed: int = 0,
    fail_closed: bool = True,
) -> Optional[str]:
    """Atomically reserve 1 capture slot for a user; returns reservation_id."""
    settings = get_settings()
    limit = max_captures if max_captures is not None else settings.MAX_USER_CAPTURES
    res_id = reservation_id or f"cap:{user_id}:{uuid.uuid4().hex}"
    counter_key = f"lens:quota:captures:{user_id}"
    res_key = f"lens:res:{res_id}"
    try:
        redis = get_redis_client()
        seed = initial_seed
        if db is not None and seed == 0 and not await redis.exists(counter_key):
            seed = await _get_persisted_capture_count(db, user_id)
        result = await redis.eval(_LUA_RESERVE, 2, counter_key, res_key, 1, limit, 0, 86400, seed)
        if not result[0]:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Capture quota exceeded (limit: {limit} captures).",
            )
        return res_id
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Capture quota Redis check failed for user %s: %s", user_id, type(exc).__name__)
        if fail_closed:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Quota service unavailable; capture creation blocked.",
            ) from exc
        return None


async def release_capture_quota(user_id: uuid.UUID, reservation_id: Optional[str]) -> bool:
    """Idempotently release 1 reserved capture slot."""
    if not reservation_id:
        return False
    counter_key = f"lens:quota:captures:{user_id}"
    res_key = f"lens:res:{reservation_id}"
    try:
        redis = get_redis_client()
        res = await redis.eval(_LUA_RELEASE, 2, counter_key, res_key)
        return bool(res)
    except Exception as exc:
        logger.warning("Failed to release capture quota for user %s: %s", user_id, type(exc).__name__)
        return False


async def reserve_daily_ingestion_budget(
    user_id: uuid.UUID,
    *,
    reservation_id: Optional[str] = None,
    max_user_daily: Optional[int] = None,
    max_global_daily: Optional[int] = None,
    fail_closed: bool = True,
) -> Optional[str]:
    """Atomically reserve per-user daily ingestion and global daily dispatch budgets."""
    settings = get_settings()
    user_limit = max_user_daily if max_user_daily is not None else settings.MAX_DAILY_INGESTIONS_PER_USER
    global_limit = max_global_daily if max_global_daily is not None else settings.MAX_GLOBAL_DAILY_JOB_DISPATCHES
    day = _today_utc()
    res_id = reservation_id or f"bud:{user_id}:{uuid.uuid4().hex}"
    user_key = f"lens:quota:daily_ingest:{user_id}:{day}"
    global_key = f"lens:quota:global_dispatch:{day}"
    res_key = f"lens:res:{res_id}"
    try:
        redis = get_redis_client()
        result = await redis.eval(
            _LUA_DAILY_BUDGET_RESERVE,
            3,
            user_key,
            global_key,
            res_key,
            user_limit,
            global_limit,
            86400,
        )
        if not result[0]:
            if result[1] == 1:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"Daily ingestion limit exceeded ({user_limit}/day).",
                )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Global daily job dispatch budget exhausted. Please try again tomorrow.",
            )
        return res_id
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Daily ingestion budget Redis check failed for user %s: %s", user_id, type(exc).__name__)
        if fail_closed:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Budget service unavailable; ingestion blocked.",
            ) from exc
        return None


async def release_daily_ingestion_budget(user_id: uuid.UUID, reservation_id: Optional[str]) -> bool:
    """Idempotently release reserved daily ingestion and global dispatch slots using stored keys."""
    if not reservation_id:
        return False
    res_key = f"lens:res:{reservation_id}"
    try:
        redis = get_redis_client()
        res = await redis.eval(_LUA_DAILY_BUDGET_RELEASE, 1, res_key)
        return bool(res)
    except Exception as exc:
        logger.warning("Failed to release daily ingestion budget for user %s: %s", user_id, type(exc).__name__)
        return False


def enforce_ingestion_enabled() -> None:
    """Raise HTTP 503 if DISABLE_INGESTION emergency kill switch is active."""
    if get_settings().DISABLE_INGESTION:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Ingestion is temporarily disabled for maintenance.",
        )
