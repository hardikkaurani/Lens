# LENS — Environment & Deployment Configuration Guide

This document describes the environment variables, validation rules, and secret-management practices for running LENS in local development, staging, and production.

---

## 1. Local Development Setup

1. Copy the root template:
   ```bash
   cp .env.example .env
   ```
2. Copy the web client template:
   ```bash
   cp apps/web/.env.example apps/web/.env.local
   ```
3. Start local backing services (PostgreSQL + pgvector, Redis, MinIO):
   ```bash
   docker compose -f infra/docker-compose.yml up -d
   ```

In `APP_ENV=development`, `services/api/app/core/config.py` provides convenient local defaults so the API and worker can start immediately without manual secret generation.

---

## 2. API & Worker Configuration

Both `services/api` and `services/worker` share the Pydantic `Settings` class in `services/api/app/core/config.py`.

### Required in Production (`APP_ENV=production`)
When `APP_ENV=production`, `Settings.validate_production_settings()` fails fast at startup if any of the following are missing, empty, or using development/placeholder values:

| Variable | Requirement in Production |
| :--- | :--- |
| `JWT_SECRET` | Required, non-placeholder, minimum 32 bytes of entropy. |
| `DATABASE_URL` | Required, `postgresql+asyncpg://` (or `postgresql://` normalized), no `localhost`/`127.0.0.1` or `lens_password`. |
| `REDIS_URL` | Required, `redis://` or `rediss://`, no `localhost`/`127.0.0.1`. |
| `S3_BUCKET` | Required, non-empty bucket name. |
| `S3_ENDPOINT` | Required, `http(s)://`, no `localhost`/`127.0.0.1`. |
| `S3_ACCESS_KEY` / `S3_SECRET_KEY` | Required, must not be `minioadmin`. |
| `CORS_ORIGINS` | Required, non-empty, no `*` wildcard, no `localhost`/`127.0.0.1`. |
| `FRONTEND_URL` | Required, `http(s)://`, no `localhost`/`127.0.0.1`. |
| `TOKEN_ENCRYPTION_KEY` | Required **only when** GitHub OAuth is enabled (`GITHUB_CLIENT_ID` or `GITHUB_CLIENT_SECRET` set). |

### Optional / Tunable Variables
- `API_HOST` (`0.0.0.0`), `API_PORT` (`8000`), `JWT_ALGORITHM` (`HS256`), `JWT_ACCESS_TOKEN_EXPIRE_MINUTES` (`10080`), `JWT_REFRESH_TOKEN_EXPIRE_DAYS` (`7`).
- `S3_REGION` (`us-east-1`), `MAX_UPLOAD_SIZE_BYTES` (`10485760`).
- `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET`, `GITHUB_WEBHOOK_SECRET`, `GITHUB_REDIRECT_URI`, `GITHUB_OAUTH_SCOPES` (`read:user,repo`).
- `EMBEDDING_PROVIDER` (`openai`), `OPENAI_API_KEY`, `EMBEDDING_MODEL`, `EMBEDDING_DIMENSION`, `HYBRID_LEXICAL_WEIGHT`, `HYBRID_SEMANTIC_WEIGHT`.

---

## 3. Next.js Web Client & Vercel Configuration

- **Build-Time (`NEXT_PUBLIC_*`):** `NEXT_PUBLIC_API_BASE_URL` and `NEXT_PUBLIC_APP_URL` are embedded into the browser bundle during `next build`. Never store secrets in `NEXT_PUBLIC_*`.
- **Runtime (Server-Only):** `INTERNAL_API_URL`, `TRUSTED_ORIGIN`, and `ALLOWED_ORIGIN` are read only on the Next.js server (e.g., `apps/web/src/lib/server-auth.ts`) and are never exposed to the browser.
- **Vercel Deployment:** Set `NEXT_PUBLIC_API_BASE_URL`, `NEXT_PUBLIC_APP_URL`, `INTERNAL_API_URL`, `TRUSTED_ORIGIN`, and `ALLOWED_ORIGIN` in Vercel Project Settings → Environment Variables for Preview and Production environments using your HTTPS origins (redeploy after changing `NEXT_PUBLIC_*` values).

---

## 4. Secret Generation & Encryption Key Format

- **JWT Secret (`JWT_SECRET`):** Generate a cryptographically random 32+ byte secret:
  ```bash
  python -c "import secrets; print(secrets.token_hex(32))"
  ```
- **Token Encryption Key (`TOKEN_ENCRYPTION_KEY`):** Used for AES-256-GCM encryption of stored GitHub OAuth tokens (`services/api/app/core/encryption.py`). Supports a 64-character hex string (32 raw bytes) or a 32+ character passphrase (derived via PBKDF2-HMAC-SHA256).
- **Rotation Warning:** Rotating `TOKEN_ENCRYPTION_KEY` without re-encrypting existing `GitHubConnection.encrypted_access_token` rows in PostgreSQL will render stored GitHub credentials unreadable.

---

## 5. Staging & Production Requirements

- Store secrets in your platform's secret manager (never commit `.env` files).
- Use separate `JWT_SECRET`, `TOKEN_ENCRYPTION_KEY`, database, Redis, and S3 buckets between staging and production.
- Diagnosing validation errors: On startup failure, Pydantic `ValidationError` names the offending variable without printing its secret value.
