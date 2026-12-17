from functools import lru_cache
from pathlib import Path
from typing import Optional

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Determine project root directory (.env location)
_current_file = Path(__file__).resolve()
# Current file is services/api/app/core/config.py -> parents[3] is root (Lens/)
_root_dir = _current_file.parents[3]
_env_path = _root_dir / ".env"


class Settings(BaseSettings):
    """Core application settings loaded from environment or .env file."""

    # Application settings
    APP_ENV: str = "development"
    API_HOST: str = "0.0.0.0"
    API_PORT: int = 8000

    # PostgreSQL + pgvector settings
    DATABASE_URL: str = (
        "postgresql+asyncpg://lens_user:lens_password@localhost:5432/lens"
    )

    # Redis settings
    REDIS_URL: str = "redis://localhost:6379/0"

    # Optional / Planned settings (loaded if present, but never required to start)
    JWT_SECRET: Optional[str] = None
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 7  # 7 days
    JWT_REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    CORS_ORIGINS: list[str] = ["http://localhost:3000", "http://127.0.0.1:3000"]
    GITHUB_CLIENT_ID: Optional[str] = None
    GITHUB_CLIENT_SECRET: Optional[str] = None
    GITHUB_WEBHOOK_SECRET: Optional[str] = None
    GITHUB_REDIRECT_URI: Optional[str] = None
    GITHUB_OAUTH_SCOPES: str = "read:user,repo"
    GITHUB_OAUTH_AUTHORIZE_URL: str = "https://github.com/login/oauth/authorize"
    GITHUB_OAUTH_TOKEN_URL: str = "https://github.com/login/oauth/access_token"
    GITHUB_API_BASE_URL: str = "https://api.github.com"
    FRONTEND_URL: str = "http://localhost:3000"
    TOKEN_ENCRYPTION_KEY: Optional[str] = None
    AI_PROVIDER: Optional[str] = None
    AI_API_KEY: Optional[str] = None
    S3_ENDPOINT: str = "http://localhost:9000"
    S3_ACCESS_KEY: str = "minioadmin"
    S3_SECRET_KEY: str = "minioadmin"
    S3_BUCKET: str = "lens-media"
    S3_REGION: str = "us-east-1"
    MAX_UPLOAD_SIZE_BYTES: int = 10 * 1024 * 1024  # 10 MB

    # Stage 15 — GitHub Activity Ingestion settings
    GITHUB_ACTIVITY_MAX_PAGES_PER_RUN: int = 5
    GITHUB_ACTIVITY_PAGE_SIZE: int = 100
    GITHUB_ACTIVITY_REQUEST_BUDGET: int = 60
    GITHUB_ACTIVITY_MAX_RECORDS_PER_CATEGORY: int = 500
    GITHUB_ACTIVITY_MAX_PRS_FOR_REVIEWS: int = 25
    GITHUB_ACTIVITY_REVIEWS_PER_PR: int = 30


    # Stage 7 — Embedding settings
    EMBEDDING_PROVIDER: str = "openai"
    OPENAI_API_KEY: Optional[str] = None
    OPENAI_BASE_URL: str = "https://api.openai.com/v1"
    GEMINI_API_KEY: Optional[str] = None
    EMBEDDING_MODEL: str = "text-embedding-3-small"
    EMBEDDING_DIMENSION: int = 1536
    EMBEDDING_BATCH_SIZE: int = 32
    EMBEDDING_TIMEOUT: float = 10.0

    # Stage 7 — Search & Hybrid Ranking settings
    HYBRID_LEXICAL_WEIGHT: float = 0.5
    HYBRID_SEMANTIC_WEIGHT: float = 0.5
    VECTOR_SIMILARITY_THRESHOLD: float = 0.2
    SEARCH_DEFAULT_LIMIT: int = 10
    SEARCH_MAX_LIMIT: int = 50

    # Stage 20.4C — Event-driven job execution settings (redis | qstash)
    JOB_EXECUTION_MODE: str = "redis"
    QSTASH_TOKEN: Optional[str] = None
    QSTASH_CURRENT_SIGNING_KEY: Optional[str] = None
    QSTASH_NEXT_SIGNING_KEY: Optional[str] = None
    QSTASH_WORKER_BASE_URL: Optional[str] = None

    # Phase 1 Financial Safety Hardening — Quotas, Rate Limits & Kill Switch
    MAX_USER_STORAGE_BYTES: int = 50 * 1024 * 1024  # 50 MB
    MAX_USER_CAPTURES: int = 50
    MAX_DAILY_INGESTIONS_PER_USER: int = 10
    MAX_GLOBAL_DAILY_JOB_DISPATCHES: int = 1000
    API_RATE_LIMIT_PER_MINUTE: int = 60
    DISABLE_INGESTION: bool = False

    @field_validator("DATABASE_URL", mode="after")
    @classmethod
    def normalize_database_url(cls, v: str) -> str:
        """Ensure standard postgresql:// URLs use the asyncpg driver."""
        if v.startswith("postgresql://"):
            return v.replace("postgresql://", "postgresql+asyncpg://", 1)
        if v.startswith("postgres://"):
            return v.replace("postgres://", "postgresql+asyncpg://", 1)
        return v

    @model_validator(mode="after")
    def validate_production_settings(self) -> "Settings":
        """Fail fast on insecure or missing configuration when APP_ENV == 'production'."""
        mode = (self.JOB_EXECUTION_MODE or "").strip().lower()
        if mode not in ("redis", "qstash"):
            raise ValueError("JOB_EXECUTION_MODE must be either 'redis' or 'qstash'.")
        self.JOB_EXECUTION_MODE = mode

        if self.APP_ENV.strip().lower() != "production":
            return self

        placeholder_markers = ("change-this", "your_", "placeholder", "example-secret")

        # 1. JWT_SECRET
        jwt_secret = (self.JWT_SECRET or "").strip()
        if not jwt_secret:
            raise ValueError("JWT_SECRET must be explicitly set in production.")
        if any(m in jwt_secret.lower() for m in placeholder_markers) or jwt_secret == "lens-development-jwt-secret-key-32-bytes-minimum-security-entropy-v1":
            raise ValueError("JWT_SECRET must not use a placeholder or development fallback value in production.")
        if len(jwt_secret) < 32 or len(jwt_secret.encode("utf-8")) < 32:
            raise ValueError("JWT_SECRET must provide at least 32 characters of secret material in production.")

        # 2. TOKEN_ENCRYPTION_KEY (required when GitHub OAuth is enabled)
        github_enabled = bool((self.GITHUB_CLIENT_ID or "").strip()) or bool((self.GITHUB_CLIENT_SECRET or "").strip())
        if github_enabled:
            enc_key = (self.TOKEN_ENCRYPTION_KEY or "").strip()
            if not enc_key:
                raise ValueError("TOKEN_ENCRYPTION_KEY must be set in production when GitHub integration is enabled.")
            if any(m in enc_key.lower() for m in placeholder_markers) or enc_key == "lens-dev-token-encryption-key-stage13-v1":
                raise ValueError("TOKEN_ENCRYPTION_KEY must not use a placeholder or development fallback value in production.")
            if len(enc_key) < 32:
                raise ValueError("TOKEN_ENCRYPTION_KEY must be at least 32 characters (or 64 hex chars) in production.")

        # 3. DATABASE_URL
        db_url = (self.DATABASE_URL or "").strip()
        if not db_url or not db_url.startswith("postgresql+asyncpg://"):
            raise ValueError("DATABASE_URL must be a valid postgresql+asyncpg:// URL in production.")
        if "lens_password" in db_url or "localhost" in db_url or "127.0.0.1" in db_url:
            raise ValueError("DATABASE_URL must not use development credentials or localhost in production.")

        # 4. REDIS_URL
        redis_url = (self.REDIS_URL or "").strip()
        if not redis_url or not (redis_url.startswith("redis://") or redis_url.startswith("rediss://")):
            raise ValueError("REDIS_URL must use redis:// or rediss:// scheme in production.")
        if "localhost" in redis_url or "127.0.0.1" in redis_url:
            raise ValueError("REDIS_URL must not point to localhost in production.")

        # 5. Object Storage (S3)
        if not (self.S3_BUCKET or "").strip():
            raise ValueError("S3_BUCKET must be set in production.")
        s3_endpoint = (self.S3_ENDPOINT or "").strip()
        if not s3_endpoint or not (s3_endpoint.startswith("https://") or s3_endpoint.startswith("http://")):
            raise ValueError("S3_ENDPOINT must be a valid http(s):// URL in production.")
        if "localhost" in s3_endpoint or "127.0.0.1" in s3_endpoint:
            raise ValueError("S3_ENDPOINT must not point to localhost in production.")
        s3_access = (self.S3_ACCESS_KEY or "").strip()
        s3_secret = (self.S3_SECRET_KEY or "").strip()
        if not s3_access or not s3_secret or s3_access == "minioadmin" or s3_secret == "minioadmin":
            raise ValueError("S3_ACCESS_KEY and S3_SECRET_KEY must not use development 'minioadmin' defaults in production.")

        # 6. CORS_ORIGINS & FRONTEND_URL
        if not self.CORS_ORIGINS:
            raise ValueError("CORS_ORIGINS must not be empty in production.")
        for origin in self.CORS_ORIGINS:
            o = origin.strip().lower()
            if o == "*":
                raise ValueError("CORS_ORIGINS must not contain wildcard '*' in production when credentials are enabled.")
            if "localhost" in o or "127.0.0.1" in o:
                raise ValueError("CORS_ORIGINS must not contain localhost or 127.0.0.1 in production.")

        frontend_url = (self.FRONTEND_URL or "").strip().lower()
        if not frontend_url or not (frontend_url.startswith("https://") or frontend_url.startswith("http://")):
            raise ValueError("FRONTEND_URL must be a valid http(s):// URL in production.")
        if "localhost" in frontend_url or "127.0.0.1" in frontend_url:
            raise ValueError("FRONTEND_URL must not point to localhost in production.")

        # 7. QStash event-driven execution settings (when JOB_EXECUTION_MODE == 'qstash')
        if mode == "qstash":
            for field_name in ("QSTASH_TOKEN", "QSTASH_CURRENT_SIGNING_KEY", "QSTASH_NEXT_SIGNING_KEY"):
                val = (getattr(self, field_name) or "").strip()
                if not val or any(m in val.lower() for m in placeholder_markers):
                    raise ValueError(f"{field_name} must be configured with a non-placeholder value when JOB_EXECUTION_MODE='qstash' in production.")
            worker_base = (self.QSTASH_WORKER_BASE_URL or "").strip().lower()
            if not worker_base or not worker_base.startswith("https://"):
                raise ValueError("QSTASH_WORKER_BASE_URL must be a valid https:// URL when JOB_EXECUTION_MODE='qstash' in production.")
            if "localhost" in worker_base or "127.0.0.1" in worker_base:
                raise ValueError("QSTASH_WORKER_BASE_URL must not point to localhost in production.")

        return self

    model_config = SettingsConfigDict(
        env_file=(_env_path, ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
        hide_input_in_errors=True,
    )


@lru_cache()
def get_settings() -> Settings:
    """Return cached singleton instance of application settings."""
    return Settings()
