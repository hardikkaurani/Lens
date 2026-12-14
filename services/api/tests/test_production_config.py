"""Tests for Stage 20.3B production configuration fail-fast validation."""

import pytest
from pydantic import ValidationError

from app.core.config import Settings


def _valid_prod_kwargs(**overrides) -> dict:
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
    }
    base.update(overrides)
    return base


def test_missing_jwt_secret_rejected_in_production() -> None:
    with pytest.raises(ValidationError) as exc_info:
        Settings(**_valid_prod_kwargs(JWT_SECRET=None))
    assert "JWT_SECRET" in str(exc_info.value)


def test_empty_jwt_secret_rejected_in_production() -> None:
    with pytest.raises(ValidationError) as exc_info:
        Settings(**_valid_prod_kwargs(JWT_SECRET="   "))
    assert "JWT_SECRET" in str(exc_info.value)


def test_placeholder_jwt_secret_rejected_in_production() -> None:
    secret_val = "change-this-insecure-secret-to-a-random-32-byte-hex-string"
    with pytest.raises(ValidationError) as exc_info:
        Settings(**_valid_prod_kwargs(JWT_SECRET=secret_val))
    msg = str(exc_info.value)
    assert "JWT_SECRET" in msg
    assert secret_val not in msg


def test_valid_production_jwt_secret_accepted() -> None:
    s = Settings(**_valid_prod_kwargs())
    assert s.APP_ENV == "production"
    assert len(s.JWT_SECRET or "") >= 32


def test_unsafe_database_defaults_rejected_in_production() -> None:
    with pytest.raises(ValidationError) as exc_info:
        Settings(**_valid_prod_kwargs(DATABASE_URL="postgresql+asyncpg://lens_user:lens_password@localhost:5432/lens"))
    assert "DATABASE_URL" in str(exc_info.value)


def test_unsafe_object_storage_credentials_rejected_in_production() -> None:
    with pytest.raises(ValidationError) as exc_info:
        Settings(**_valid_prod_kwargs(S3_ACCESS_KEY="minioadmin", S3_SECRET_KEY="minioadmin"))
    assert "S3_ACCESS_KEY" in str(exc_info.value)


def test_localhost_production_cors_rejected() -> None:
    with pytest.raises(ValidationError) as exc_info:
        Settings(**_valid_prod_kwargs(CORS_ORIGINS=["http://localhost:3000"]))
    assert "CORS_ORIGINS" in str(exc_info.value)


def test_wildcard_cors_with_credentials_rejected_in_production() -> None:
    with pytest.raises(ValidationError) as exc_info:
        Settings(**_valid_prod_kwargs(CORS_ORIGINS=["*"]))
    assert "CORS_ORIGINS" in str(exc_info.value)


def test_missing_github_encryption_key_rejected_when_github_enabled() -> None:
    with pytest.raises(ValidationError) as exc_info:
        Settings(**_valid_prod_kwargs(GITHUB_CLIENT_ID="gh_client_123", TOKEN_ENCRYPTION_KEY=None))
    assert "TOKEN_ENCRYPTION_KEY" in str(exc_info.value)


def test_github_encryption_optional_when_integration_disabled() -> None:
    s = Settings(**_valid_prod_kwargs(GITHUB_CLIENT_ID=None, GITHUB_CLIENT_SECRET=None, TOKEN_ENCRYPTION_KEY=None))
    assert s.TOKEN_ENCRYPTION_KEY is None


def test_development_defaults_continue_to_work() -> None:
    s = Settings(APP_ENV="development")
    assert s.APP_ENV == "development"
    assert "localhost" in s.DATABASE_URL


def test_validation_errors_never_disclose_supplied_secret_values() -> None:
    short_secret = "super-sensitive-short-secret"
    with pytest.raises(ValidationError) as exc_info:
        Settings(**_valid_prod_kwargs(JWT_SECRET=short_secret))
    assert short_secret not in str(exc_info.value)
