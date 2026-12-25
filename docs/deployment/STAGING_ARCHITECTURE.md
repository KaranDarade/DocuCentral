# DocuCentral — Remote Staging Architecture, Recovery & Acceptance Guide

## 1. Remote Staging Topology

DocuCentral preserves its modular-monolith architecture backed by PostgreSQL 18 (`pgvector`) without adding Redis, Celery, Kubernetes, or microservices:

```text
Internet (HTTPS 443)
  │
  ▼
Caddy TLS Reverse Proxy (deploy/caddy/Caddyfile)
  ├── /api/*, /health* ──► FastAPI API Container (backend:8000, docucentral_app)
  │                          ▲
  └── /*               ──► Next.js 15 Standalone (frontend:3000) ──► runtime proxy fallback
                             (no backend secrets exposed)

Private Network:
  ├── FastAPI API Container ──► PostgreSQL 18 + pgvector (db:5432 or managed RDS/Neon/Cloud SQL)
  ├── Dedicated Worker Container (worker, docucentral_worker) ──► Poll + Leases + OCR/AI/RAG/Webhooks
  └── Both backend & worker ──► S3-compatible Bucket (AWS S3 / Cloudflare R2 / MinIO)
                             ──► SMTP TLS Relay (SES / Postmark / Mailpit in staging)
                             ──► AI Chat + Independent EMBEDDING_PROVIDER (Gemini / OpenAI / Ollama)
```

## 2. Host Sizing Recommendations

- **Do NOT use an 8 GB developer laptop** to run the full production/staging container stack (`db` + `backend` + `worker` + `frontend` + `proxy`) alongside RapidOCR or Ollama.
- **Recommended Single-Node Staging Host:** `>= 4 vCPU / 16 GB RAM / 60 GB SSD` Linux VM (Ubuntu 24.04 LTS), or `4 GB–8 GB RAM` App VM paired with **Managed PostgreSQL 18 (`pgvector`)** + **Managed S3/R2**.
- **Portfolio Demo Planning Note:** For a low-concurrency interview/portfolio demonstration using synthetic documents and deterministic AI (`WORKER_MAX_CONCURRENT_JOBS=1`, no Ollama), a single-node AWS `ap-southeast-2` (Sydney) `m7i-flex.large` (`2 vCPU / 8 GiB RAM`) deployment with reduced Compose memory caps and swap is planned separately. That AWS overlay and CloudFormation template are **not yet created or provisioned** in this repository.
- Ensure `POSTGRES` connection limits comfortably cover `backend` (`DB_POOL_SIZE=5`, `DB_MAX_OVERFLOW=10`) + `worker` (`WORKER_MAX_CONCURRENT_JOBS + 1`).

## 3. Environment & Secret Management

- **Minimum Docker Compose version:** `>= v2.24.4` (required by `ports: !reset []` in `docker-compose.staging.yml` so `db`, `backend`, and `frontend` clear all inherited development host ports, leaving ONLY `proxy` exposing `80` and `443`).
- Generate `SECRET_KEY` via `openssl rand -hex 32` (`>= 32` cryptographically random chars) and unique strong passwords (`>= 12` chars) for `POSTGRES_PASSWORD`, `APP_DB_PASSWORD`, `WORKER_DB_PASSWORD`, and `MIGRATOR_DB_PASSWORD`.
- **Fail-closed defaults:** `docker-compose.staging.yml` and `deploy/caddy/Caddyfile` have no credential or localhost fallbacks; missing `SECRET_KEY`, DB passwords, `STAGING_DOMAIN`, `CORS_ORIGINS`, `FRONTEND_URL`, `STORAGE_BACKEND`, `EMAIL_PROVIDER`, `AI_PROVIDER`, or `EMBEDDING_PROVIDER` fail Compose rendering immediately, and `Settings` rejects known development fallback values, accidental `APP_ENV=development`, or `SESSION_COOKIE_SECURE=false`.
- Verify staging Compose topology before deploy:
  ```bash
  python3 deploy/scripts/check-staging-compose.py
  ```
- Keep all credentials in the host secret manager or protected `.env` (`chmod 600 .env`, never committed to Git).
- **Zero frontend secret leakage:** `frontend` receives ONLY `BACKEND_INTERNAL_URL` (runtime App Router proxy). Never expose `SECRET_KEY`, database URLs, S3 keys, SMTP passwords, or AI API keys under `NEXT_PUBLIC_*` or `frontend.environment`.
- **AI Audit Assistant Governance & Privacy Defaults:**
  - `AUDIT_ASSISTANT_ALLOW_EXTERNAL_AI` defaults fail-closed to `false` in Config and `docker-compose.staging.yml` (`check-staging-compose.py` verifies `12` fail-closed variables). Cloud providers (`gemini` / `openai`) and untrusted non-loopback `ollama` URLs are rejected unless explicitly opted in.
  - Non-loopback private Ollama instances require explicit `AUDIT_ASSISTANT_TRUSTED_OLLAMA_HOSTS` / `AUDIT_ASSISTANT_TRUSTED_OLLAMA_CIDRS` allowlists (`PinnedIPTransport` enforces pinned socket IPs, original `Host`/TLS SNI verification, `trust_env=False`, and zero redirects).
  - Assistant usage is **Admin-only**, strictly read-only (schema-validated structured `AuditQueryIntent`, zero AI-generated SQL, no persisted conversation history), with PII stripped before Stage 2 explanation payloads (`audit.assistant_queried` stores metadata/counts/filters without raw question text) and an external-AI disclosure banner shown in the UI prior to submission when enabled.
  - Long-running assistant inferences hold a dedicated `audit_assistant` execution lease (`0008_audit_assistant_lease_kind`) with background heartbeat renewal so organization deactivation drains cleanly.
  - Rate limiting (`AUDIT_ASSISTANT_RATE_LIMIT_MAX_REQUESTS=15` / `AUDIT_ASSISTANT_RATE_LIMIT_WINDOW_SECONDS=60` per `(organization_id, user_id)`) is **process-local in-memory**; multi-replica API deployments multiply effective allowance per worker process unless fronted by shared gateway throttling.
- **Staging TLS, Webhooks & Security Headers:** `APP_ENV=production`, `SESSION_COOKIE_SECURE=true`, `TRUST_PROXY_HEADERS=true`, `OUTBOUND_WEBHOOKS_ENABLED=false` (default kill-switch in both `backend` and `worker`, checked by `check-staging-compose.py`), `WEBHOOK_ALLOW_PRIVATE_IPS=false` (enforcing `PinnedIPTransport` DNS-rebinding pinning and strict IP/URL blocking), and exact non-local `https://` URLs in `CORS_ORIGINS` and `FRONTEND_URL`. Next.js production builds (`frontend/next.config.ts` / `frontend/src/lib/security-headers.ts`) emit strict `Content-Security-Policy` (no `'unsafe-eval'`, `frame-ancestors 'none'`, `img-src 'self' blob:`, `object-src 'none'`), `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy`, and `Permissions-Policy` on `/((?!api(?:/|$)).*)`; `deploy/caddy/Caddyfile` does not set `CSP` or `X-Frame-Options`, allowing both Next.js frontend headers and FastAPI's `/api/v1/documents/{id}/download?inline=true` (`SAMEORIGIN` + `sandbox` CSP) to pass through intact.
- **Keyless AWS S3 IAM Auth:** When `STORAGE_BACKEND=s3` uses an EC2 IAM instance profile, leave `S3_ENDPOINT_URL`, `S3_ACCESS_KEY_ID`, and `S3_SECRET_ACCESS_KEY` blank; `S3StorageBackend.__init__` normalizes blank/whitespace strings to `None` so `boto3` falls back to its standard credential chain (live AWS S3 verification remains pending deployment).

## 4. Embedding Model Separation & Re-Indexing Cutover

1. `AI_PROVIDER` controls structured classification/extraction & streaming chat; `EMBEDDING_PROVIDER` independently controls vector embeddings (defaulting to `AI_PROVIDER` only when unset).
2. **Never mix vector models in one un-migrated index.** `handle_index_document` stamps `metadata_json = {"embedding_provider", "embedding_model", "embedding_dim"}` (`768` fixed) on every chunk, and `RAGService.hybrid_search` excludes chunks stamped with a mismatched model from dense similarity scoring.
3. **Gemini API Warning:** `text-embedding-004` is retired (returns 404). Verify available model IDs on your API project via `GET /v1beta/models` (e.g. `gemini-embedding-001` or `gemini-embedding-2` with `outputDimensionality=768`, plus an active chat Flash model).
4. **Safe Cutover Procedure:**
   - Before switching `EMBEDDING_PROVIDER` globally, audit existing inventory:
     ```bash
     docker compose -f docker-compose.yml -f docker-compose.staging.yml exec -T backend \
       uv run python -m app.rag.reindex
     ```
   - Update `EMBEDDING_PROVIDER` / target embed model on worker + API, then trigger monotonic re-indexing (`--sequence` > prior sequence):
     ```bash
     docker compose -f docker-compose.yml -f docker-compose.staging.yml exec -T backend \
       uv run python -m app.rag.reindex --apply --sequence 2
     ```
   - Monitor queue completion (`processing_jobs` where `job_type='index_document'`) before relying on dense retrieval for all tenants. Rollback simply restores prior `EMBEDDING_PROVIDER` and increments `--sequence`.

## 5. End-to-End Backup & Restore Procedure (PostgreSQL + Object Storage)

### Requirements
- **PostgreSQL 18 (`pgvector`):** Daily encrypted `pg_dump --format=custom` (or managed PITR), retained >= 30 days (staging) / >= 90 days (production).
- **S3-Compatible Object Storage:** Enable server-side encryption (`SSE-S3` / KMS), **Bucket Versioning**, private ACL (`Block Public Access`), and lifecycle retention aligned with `run_retention_cleanup`.

### Coordinated Backup & Verification
1. Snapshot PostgreSQL:
   ```bash
   pg_dump "$MIGRATOR_SYNC_URL" --format=custom --file="docucentral_$(date +%F).dump"
   ```
2. Sync/replicate S3 bucket snapshot (prefix `orgs/`) or capture version timestamp (`rclone sync` / AWS S3 Replication / R2 bucket snapshot).
3. Run cross-reference integrity audit (streaming SHA-256 check + missing/orphan check):
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.staging.yml exec -T backend \
     uv run python -m app.storage.recovery --verify-checksums
   ```

### Clean Restore & Recovery Runbook
1. Provision empty PostgreSQL 18 (`pgvector`) database with the 4 least-privilege roles (`docker/init-roles.sh`) and run:
   ```bash
   pg_restore --no-owner --role=docucentral_migrator -d docucentral_restore docucentral_YYYY-MM-DD.dump
   ```
2. Restore object storage prefix `orgs/` to the target staging bucket BEFORE enabling worker processing.
3. Verify `verify_storage_and_db_consistency` exits `0` (`--verify-checksums`):
   - **If `missing_in_storage` is non-empty:** Restore missing object versions from S3 Versioning / replica snapshot, or mark affected documents failed before opening traffic.
   - **If `checksum_mismatches` is non-empty:** Treat object store restore as corrupted/partial; halt traffic and re-sync the affected keys from immutable backup versions.
   - **If `orphaned_in_storage` is non-empty (partial upload prior to DB snapshot):** Quarantine orphaned keys to an audit prefix (`quarantine/`) rather than deleting blindly until confirmed unreferenced.
4. Execute `./deploy/scripts/staging-smoke.sh` and verify document preview (`?inline=true`) + download end-to-end.

## 6. Deployment, Monitoring, Worker Recovery & Rollback

- **Deploy:** `docker compose -f docker-compose.yml -f docker-compose.staging.yml up -d --build`
- **Migrations:** Run automatically before API startup (`alembic upgrade head` using non-superuser `docucentral_migrator`), or run manually first cleanly in maintenance windows. Note: on managed PostgreSQL or any fresh database where `pgvector` is available on the server, a database administrator (`postgres`/superuser) must execute `CREATE EXTENSION IF NOT EXISTS vector;` inside the target database before `docucentral_migrator` runs `alembic upgrade head` (migration `0001_phase1_foundation` treats an already-provisioned `vector` extension as a privilege-free `IF NOT EXISTS` no-op, whereas environments without `pgvector` use the `embedding_arr` fallback).
- **Monitoring & Logs:** Probe `GET /health` and `GET /health/ready`; alert on container restarts, 5xx spikes, `processing_jobs` with `status='dead'`, and disk/memory thresholds.
- **Worker Recovery & Dead-Letter Replay:** Stuck leases are automatically reaped after `WORKER_LEASE_SECONDS`. Dead-letter jobs (`status='dead'`) preserve `last_error`; after fixing root cause (e.g., temporary upstream outage), replay via `POST /api/v1/documents/{id}/reprocess`.
- **Rollback:** Check out previous Git tag/commit (`git checkout <prev_sha>`), run `alembic downgrade -1` only if a schema migration was included and is backward-incompatible, and redeploy `up -d`.

## 7. Current Readiness Distinction (at `b017f75`)

- **Working configuration in repository:** Generic `docker-compose.staging.yml`, `deploy/caddy/Caddyfile`, `deploy/scripts/staging-smoke.sh`, and `docker/init-roles.sh`.
- **Automated configuration & security validation (in CI):** `docker compose config --quiet`, `deploy/scripts/check-staging-compose.py` (12 required fail-closed variables + `OUTBOUND_WEBHOOKS_ENABLED=false` + Caddy-only ports `80`/`443`), `backend/tests/test_staging_security.py`, `frontend/src/__tests__/next-security-headers.test.ts`, and Playwright E2E security-header checks.
- **Actual AWS deployment:** **Not yet performed** (no AWS overlay, CloudFormation template, EC2 instance, or S3 bucket provisioned).
- **Live external integration verification:** **Pending** for AWS S3/IAM, external SMTP relay, and cloud Gemini/OpenAI APIs. Local Ollama inference, synthetic OCR corpus, and local `pg_dump`/`pg_restore` were historically verified on `2026-12-03` (see [MASTER_BUILD_STATUS.md](../implementation/MASTER_BUILD_STATUS.md)).

## 8. Staging Acceptance Test Checklist

### Authentication & Tenancy
- [ ] User registration / org invitation acceptance (verified via test inbox, never sending external customer emails)
- [ ] Login, logout, logout-all, password reset single-use token, idle & absolute session expiration
- [ ] CSRF `X-Requested-With` enforcement on mutations and `Secure; HttpOnly; SameSite=Lax` cookies over HTTPS
- [ ] Multi-org switching & RBAC restrictions (`admin` / `reviewer` / `viewer` / `member`)
- [ ] Cross-tenant `404` isolation on documents, previews, reviews, workflows, and RAG conversations

### Documents & Processing
- [ ] PDF, scanned OCR PDF, DOCX, XLSX uploads (`<= 50 MB`) persisted to object storage
- [ ] Valid `> 10 MB` OOXML upload passes; ZIP bomb / traversal / exe-as-PDF rejected (`415`)
- [ ] Parsing, RapidOCR, classification, extraction, deterministic validation, and HITL approve/correct/reject
- [ ] Inline `SAMEORIGIN` sandboxed Blob preview, original-filename attachment download, multi-tab org isolation, and soft-delete

### RAG & Citations
- [ ] Chunking + embedding indexing (`rag_embedding_dim=768`, stamped `metadata_json`)
- [ ] Hybrid retrieval + HNSW `iterative_scan` with grounded source citations (`[C1]`)
- [ ] Unsupported-question abstention without hallucinated facts
- [ ] Conversation creator privacy across same-tenant roles & cancellation/concurrent SSE stream pool safety (`checkedout == 0`)

### Workflows & External Integrations
- [ ] Asynchronous webhook delivery outside DB TX, HMAC `X-DocuCentral-Signature` verification, SSRF block, 5xx retry, and duplicate suppression
- [ ] Live S3-compatible bucket upload, streaming download, object deletion, and `recovery --verify-checksums`
- [ ] Live SMTP STARTTLS + auth delivery in test sink/inbox with zero tokens logged
- [ ] Live Cloud AI / Ollama extraction & SSE streaming on synthetic non-sensitive invoice

### Operations
- [ ] Clean-slate Alembic migration (`upgrade head`, `downgrade -1`, `upgrade head`) under `docucentral_migrator`
- [ ] Worker restart mid-run + lease reaper recovery & dead-letter replay
- [ ] Structured JSON logs clean of secrets & PII
- [ ] Coordinated Postgres + object storage backup and restore verified cleanly with preview/download
- [ ] Application rollback rehearsal cleanly executed
