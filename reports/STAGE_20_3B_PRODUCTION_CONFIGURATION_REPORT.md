# LENS — STAGE 20.3B: PRODUCTION CONFIGURATION HARDENING REPORT
**Baseline Branch & Commit:** `feat/stage-20-3b-production-config` (branched from `548a5c2dfe685aa61ce2adf68b85705245ce9a32`)  
**Date:** 2026-12-01  
**Status:** Complete — All 91 Backend Tests Passing

---

## 1. Git Baseline
- **Branch:** `feat/stage-20-3b-production-config`
- **Base Commit SHA:** `548a5c2dfe685aa61ce2adf68b85705245ce9a32`
- **Preserved Untracked Items:** `reports/`, `comment_patch.json`

## 2. Files Changed / Created
- `services/api/app/core/config.py` (modified): Added `@model_validator(mode="after") def validate_production_settings(self)` for fail-fast production validation.
- `apps/web/.gitignore` (modified): Added `!.env.example` exception so `apps/web/.env.example` is tracked by Git.
- `apps/web/.env.example` (created): Documented `NEXT_PUBLIC_API_BASE_URL`, `NEXT_PUBLIC_APP_URL`, `INTERNAL_API_URL`, `TRUSTED_ORIGIN`, and `ALLOWED_ORIGIN`.
- `docs/deployment/environment-configuration.md` (created): Documented local setup, production/optional variables, Next.js/Vercel build-time vs. runtime variables, secret generation, AES-256-GCM key format, and rotation warnings.
- `services/api/tests/test_production_config.py` (created): Added 12 focused tests for production configuration validation.

## 3. Production Validation Behavior
When `APP_ENV=production`, `Settings` fails fast at instantiation if:
- `JWT_SECRET` is missing, empty, `< 32` bytes, or uses a placeholder/dev fallback.
- `TOKEN_ENCRYPTION_KEY` is missing, empty, `< 32` chars, or uses a placeholder/dev fallback **when GitHub OAuth is enabled** (`GITHUB_CLIENT_ID` or `GITHUB_CLIENT_SECRET` set).
- `DATABASE_URL` does not use `postgresql+asyncpg://` or contains `localhost`, `127.0.0.1`, or `lens_password`.
- `REDIS_URL` does not use `redis://`/`rediss://` or points to `localhost`/`127.0.0.1`.
- `S3_BUCKET` is empty, `S3_ENDPOINT` points to `localhost`/`127.0.0.1`, or `S3_ACCESS_KEY`/`S3_SECRET_KEY` use `minioadmin`.
- `CORS_ORIGINS` is empty, contains `*`, or contains `localhost`/`127.0.0.1`.
- `FRONTEND_URL` is invalid or points to `localhost`/`127.0.0.1`.

Validation errors name the offending variable without ever exposing supplied secret values.

## 4. Test Results
- `services\api\.venv\Scripts\python -m pytest services/api/tests/test_production_config.py -v`: **Exit code 0** — **12 passed, 0 failed** in `0.42s`.
- `services\api\.venv\Scripts\python -m pytest services/api/tests -q`: **Exit code 0** — **91 passed, 0 failed, 3 warnings** in `35.88s`.
- `npm --prefix apps/web test`: **Exit code 0** — **191 passed (10 test files), 0 failed** in `29.98s`.

## 5. Remaining Deployment Blockers
- Container definitions (`Dockerfile`s for `services/api`, `services/worker`, `apps/web`).
- CI/CD workflows (`.github/workflows/`).
- Release migration hook (`alembic upgrade head`).

## 6. Safety Confirmation
- No production secrets were generated or exposed.
- No deployment, push, merge, or PR occurred.
