# DocuCentral Staging & Production Deployment Runbook

## 1. Prerequisites
- PostgreSQL 18 with the `vector` (`pgvector`) extension installed (`pgvector/pgvector:pg18`).
- Dedicated four-role database setup initialized via `docker/init-roles.sh`:
  - `docucentral_migrator` (`NOSUPERUSER`, schema owner running Alembic migrations)
  - `docucentral_app` (`NOINHERIT NOBYPASSRLS`, FastAPI runtime role)
  - `docucentral_worker` (`NOINHERIT NOBYPASSRLS`, background queue/reaper runtime role)
  - `docucentral_queue_definer` (`NOLOGIN BYPASSRLS`, owns queue/reaper/invite `SECURITY DEFINER` control-plane functions only)
- Object storage: configure `STORAGE_BACKEND=s3` (AWS S3, Cloudflare R2, or MinIO) for multi-instance production deployments, or mount a shared persistent volume (`docucentral_storage:/app/data/storage`) on single-host Docker Compose.
- Email: configure `EMAIL_PROVIDER=smtp` and TLS credentials for password reset and organization invite links.

## 2. Production Security Checklist
1. Generate a high-entropy `SECRET_KEY` (>= 32 characters; also used for HMAC webhook signing).
2. Set `APP_ENV=production`, `SESSION_COOKIE_SECURE=true`, and exact HTTPS origins in `CORS_ORIGINS` / `FRONTEND_URL`.
3. Set `TRUST_PROXY_HEADERS=true` only when FastAPI sits behind Next.js / reverse proxy that overwrites `X-Forwarded-For` / `X-Real-IP`.
4. Keep `WEBHOOK_ALLOW_PRIVATE_IPS=false` (enforces DNS + IPv4/IPv6 SSRF protection blocking loopback, RFC1918, and link-local ranges).
5. Run database migrations strictly with `MIGRATOR_DATABASE_URL` pointing to `docucentral_migrator`:
   ```bash
   uv run alembic upgrade head
   ```
6. Start API and Worker independently:
   - API: `uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000`
   - Worker: `python -m app.processing.worker`

## 3. Verification & Rollback
- Health probes: `GET /health` (liveness) and `GET /health/ready` (PostgreSQL connectivity).
- Rollback one schema revision: `uv run alembic downgrade -1`.
- Backup PostgreSQL nightly (`pg_dump --format=custom`) and snapshot the object store / `pgdata` volume at `/var/lib/postgresql`.
