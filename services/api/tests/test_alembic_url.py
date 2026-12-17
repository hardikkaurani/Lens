import ssl
from sqlalchemy.ext.asyncio import create_async_engine
import pytest

from app.db.url import normalize_asyncpg_url


def test_normalize_neon_url_with_sslmode_and_channel_binding():
    url = "postgresql://user:pass@ep-example.aws.neon.tech/neondb?sslmode=require&channel_binding=require"
    normalized, connect_args = normalize_asyncpg_url(url)
    assert normalized == "postgresql+asyncpg://user:pass@ep-example.aws.neon.tech/neondb"
    assert connect_args == {"ssl": "require"}


def test_normalize_url_without_ssl_query_params():
    url = "postgresql+asyncpg://lens_user:lens_password@localhost:5432/lens"
    normalized, connect_args = normalize_asyncpg_url(url)
    assert normalized == url
    assert connect_args == {}


def test_normalize_url_preserves_other_query_params():
    url = "postgresql+asyncpg://user:pass@localhost:5432/lens?application_name=lens&sslmode=disable"
    normalized, connect_args = normalize_asyncpg_url(url)
    assert normalized == "postgresql+asyncpg://user:pass@localhost:5432/lens?application_name=lens"
    assert connect_args == {"ssl": "disable"}


def test_normalize_url_verify_ca_and_verify_full_preserve_cert_verification():
    _, ca_args = normalize_asyncpg_url("postgresql://u:p@host/db?sslmode=verify-ca")
    assert isinstance(ca_args["ssl"], ssl.SSLContext)
    assert ca_args["ssl"].verify_mode == ssl.CERT_REQUIRED
    assert ca_args["ssl"].check_hostname is False

    _, full_args = normalize_asyncpg_url("postgresql://u:p@host/db?sslmode=verify-full")
    assert isinstance(full_args["ssl"], ssl.SSLContext)
    assert full_args["ssl"].verify_mode == ssl.CERT_REQUIRED
    assert full_args["ssl"].check_hostname is True


def test_normalize_url_rejects_unsupported_sslmode():
    with pytest.raises(ValueError, match="Unsupported sslmode"):
        normalize_asyncpg_url("postgresql://u:p@host/db?sslmode=prefer")


def test_runtime_create_async_engine_accepts_normalized_neon_url():
    url = "postgresql://user:pass@ep-example.aws.neon.tech/neondb?sslmode=require&channel_binding=require"
    normalized, connect_args = normalize_asyncpg_url(url)
    engine = create_async_engine(normalized, connect_args=connect_args)
    assert engine.url.drivername == "postgresql+asyncpg"
    assert "sslmode" not in engine.url.query
    assert "channel_binding" not in engine.url.query
