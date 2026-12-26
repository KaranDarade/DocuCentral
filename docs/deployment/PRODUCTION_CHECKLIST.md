# DocuCentral Staging & Production Deployment Runbook

> **Project Context:** DocuCentral is an interview and portfolio demonstration project using synthetic documents only (not a commercial production SaaS handling real customer documents).

## 1. Prerequisites
- PostgreSQL 18 with the `vector` (`pgvector`) extension installed (`pgvector/pgvector:pg18`). When `pgvector` is installed on the server, a privileged database administrator (`postgres` or equivalent) **must** pre-provision `CREATE EXTENSION IF NOT EXISTS vector;` in each target database before `docucentral_migrator` (`NOSUPERUSER`) runs Alembic migrations (`docker/init-roles.sh` and CI do this automatically; environments lacking `pgvector` fall back automatically to `embedding_arr`).
- Dedicated four-role database setup initialized via `docker/init-roles.sh`:
  - `docucentral_migrator` (`NOSUPERUSER`, schema owner running Alembic migrations)
  - `docucentral_app` (`NOINHERIT NOBYPASSRLS`, FastAPI runtime role)
  - `docucentral_worker` (`NOINHERIT NOBYPASSRLS`, background queue/reaper runtime role)
  - `docucentral_queue_definer` (`NOLOGIN BYPASSRLS`, owns the 6 queue/reaper/cleanup/invite `SECURITY DEFINER` control-plane functions only)
- Object storage: configure `STORAGE_BACKEND=s3` (AWS S3, Cloudflare R2, or MinIO) for multi-instance or cloud-backed deployments, or mount a shared persistent volume (`docucentral_storage:/app/data/storage`) on single-host Docker Compose. When using AWS IAM instance-profile credentials on EC2, leave `S3_ENDPOINT_URL`, `S3_ACCESS_KEY_ID`, and `S3_SECRET_ACCESS_KEY` blank (`S3StorageBackend.__init__` normalizes empty/whitespace values to `None` so `boto3` uses its standard credential provider chain).
- Email: configure `EMAIL_PROVIDER=smtp` and TLS credentials for real password-reset and organization-invite email delivery; `EMAIL_PROVIDER=console` logs messages locally for synthetic demos when explicitly set.

## 2. Production Security Checklist
1. Generate a high-entropy `SECRET_KEY` (>= 32 characters; also used for HMAC webhook signing).
2. Set `APP_ENV=production`, `SESSION_COOKIE_SECURE=true`, exact HTTPS origins in `CORS_ORIGINS` / `FRONTEND_URL`, and `BACKEND_INTERNAL_URL` for the runtime Next.js App Router proxy.
3. Keep `RAG_EMBEDDING_DIM=768` matching the `vector(768)` column in `document_chunks`. Ensure your chosen `AI_PROVIDER` (`gemini`, `openai`, or `ollama`), `STORAGE_BACKEND` (`s3` or `local`), and `EMAIL_PROVIDER` (`smtp` or `console`) credentials are set — startup fails fast when required provider keys are missing.
4. Set `TRUST_PROXY_HEADERS=true` only when FastAPI sits behind Caddy on a trusted proxy network, and pin `TRUSTED_PROXY_CIDRS` to the reverse proxy's exact IP/CIDR (e.g. `["172.30.0.2/32"]` in `docker-compose.staging.yml` where Caddy sets `X-Real-IP {remote_host}`; default is loopback-only `["127.0.0.0/8", "::1/128"]` so non-proxy application containers cannot spoof forwarding headers).
5. Keep `OUTBOUND_WEBHOOKS_ENABLED=false` (default kill-switch in both `backend` and `worker` for portfolio/staging demos) and keep `WEBHOOK_ALLOW_PRIVATE_IPS=false` (enforces `PinnedIPTransport` DNS-rebinding pinning, strict URL/IPv4/IPv6 blocking including loopback/RFC1918/link-local/CGNAT/NAT64/IPv4-mapped IPv6, `trust_env=False`, `follow_redirects=False`, unbuffered streaming bounds, finite bounded DNS pools, and a `15.0s` overall delivery deadline).
6. Keep `AUDIT_ASSISTANT_ALLOW_EXTERNAL_AI=false` unless external cloud inference is explicitly approved for anonymized audit explanations. When routing AI Audit Assistant requests to a non-loopback local Ollama server, configure explicit hostnames/CIDRs in `AUDIT_ASSISTANT_TRUSTED_OLLAMA_HOSTS` / `AUDIT_ASSISTANT_TRUSTED_OLLAMA_CIDRS` (`PinnedIPTransport` pins resolved IPs, preserves `Host`/TLS SNI, and blocks redirects; DNS timeout is validated finite `0 < t <= 30.0` and concurrency `1..16` with isolated per-subsystem pools). Note that the assistant rate limiter (`AUDIT_ASSISTANT_RATE_LIMIT_MAX_REQUESTS=15` per `AUDIT_ASSISTANT_RATE_LIMIT_WINDOW_SECONDS=60` keyed by `(organization_id, user_id)`) is process-local in-memory.
7. Preserve frontend security headers emitted by `frontend/next.config.ts` / `frontend/src/lib/security-headers.ts` (`Content-Security-Policy` without `'unsafe-eval'` in production, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy`, `Permissions-Policy`) on `/((?!api(?:/|$)).*)`, leaving `/api/*` free for FastAPI's `?inline=true` `sandbox` CSP and `SAMEORIGIN` framing.
8. Run database migrations strictly with `MIGRATOR_DATABASE_URL` pointing to `docucentral_migrator`:
   ```bash
   uv run alembic upgrade head
   ```
9. Start API and Worker independently:
   - API: `uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000`
   - Worker: `python -m app.processing.worker`

## 3. Verification, Storage Integrity & Rollback
- Health probes: `GET /health` (liveness) and `GET /health/ready` (PostgreSQL connectivity).
- Smoke check script: `BASE_URL="https://<your-host>" ./deploy/scripts/staging-smoke.sh` (currently checks `/api/v1/documents/{id}/download` framing headers; verify frontend CSP/`DENY`/`Permissions-Policy`/`HSTS` headers on `/login` as an additional check).
- Cross-check DB metadata vs S3/local objects (including SHA-256 digests): `uv run python -m app.storage.recovery --verify-checksums`.
- Audit/cutover RAG embedding index models safely: `uv run python -m app.rag.reindex`.
- Rollback one schema revision: `uv run alembic downgrade -1`.
- Dependency audit note: `.github/workflows/ci.yml` temporarily passes `--ignore-vuln CVE-2026-137940` (`GHSA-rr9w-vmjp-9cg9`) for Pillow `13.0.0` (`ImageMath` is unused in DocuCentral); remove once Pillow `13.1.0` is released.
- Backup PostgreSQL nightly (`pg_dump --format=custom`) with S3 versioning & encryption enabled; follow [STAGING_ARCHITECTURE.md](STAGING_ARCHITECTURE.md) for coordinated Postgres + object-storage restore verification.

## 4. Current Deployment & Verification Status (at `b017f75`)

| Area | Status | Evidence / Distinction |
| :--- | :--- | :--- |
| Generic staging Compose, Caddyfile & smoke script | Config present in repo | `docker-compose.staging.yml`, `deploy/caddy/Caddyfile`, `deploy/scripts/staging-smoke.sh` |
| Staging Compose security validation & header checks | Automated validation configured in CI | `deploy/scripts/check-staging-compose.py`, `backend/tests/test_staging_security.py`, `frontend/src/__tests__/next-security-headers.test.ts`, Playwright header spec |
| AWS staging overlay, CloudFormation & bootstrap scripts | Pending | Planned for `ap-southeast-2` (Sydney); not yet created or provisioned |
| Actual AWS deployment | Not yet deployed | Zero AWS resources provisioned |
| Live external integrations (`S3`, `SMTP`, `Gemini`/`OpenAI`) | Pending | Unit/mocked tests exist; live external credentials/buckets not yet verified |
| Local Ollama inference & backup/restore rehearsal | Historically verified locally (`2026-12-03`) | Recorded in [MASTER_BUILD_STATUS.md](../implementation/MASTER_BUILD_STATUS.md); not re-run on remote staging |
