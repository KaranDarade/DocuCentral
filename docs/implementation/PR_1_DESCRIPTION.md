# PR #1 — DocuCentral Enterprise Platform & Stabilization Baseline

**Proposed PR Title:** `feat(platform): complete multi-tenant DocuCentral foundation, hardening, and PR #1 stabilization`

**Branch:** `feature/phase-1-foundation` -> `main`
**Pull Request:** https://github.com/KaranDarade/DocuCentral/pull/1
**PR Series:** **PR #1 of 3** (PR #1: Platform & Stabilization; PR #2: Audit Detail, Immutability & Org Lifecycle; PR #3: AI Audit Assistant)

---

## Summary of Implemented Changes

### Core Multi-Tenant Platform & Hardening (Stages 0–11)
- **Database & Least-Privilege Tenancy:** PostgreSQL 18 + pgvector schema (`0001`–`0006`) with 4 distinct database roles (`docucentral_migrator`, `docucentral_app`, `docucentral_worker`, `docucentral_queue_definer`), `FORCE ROW LEVEL SECURITY` scoped by `app.current_org_id`, and `SECURITY DEFINER` queue/maintenance functions.
- **Document Storage & Ingestion:** Two-phase (`TX1` upload intent -> storage write -> `TX2` document/version/job commit), magic-byte MIME inspection, SHA-256 verification, bounded streaming OOXML archive validation (`validate_ooxml_archive` without skipping >10 MB valid files), `LocalStorageBackend` / streaming `S3StorageBackend`, and `app.storage.recovery`.
- **Parsing, Extraction & Human-in-the-Loop Review:** Async parsing (PDF/DOCX/XLSX/PPTX/HTML/images + RapidOCR fallback), configurable `AI_PROVIDER` (`deterministic` / `ollama` / `gemini` / `openai`) and decoupled `EMBEDDING_PROVIDER`, deterministic validation rules (`required`, `math_sum_equals`, strict finite-number and date checks on `ReviewService.submit_decision` with HTTP `422` atomicity), side-by-side Blob PDF preview in review & document detail (`X-Frame-Options: SAMEORIGIN` + strict CSP `sandbox` only on allowlisted inline previews), and soft-archive exclusion from active review queues.
- **Hybrid RAG & Knowledge Base:** Pgvector cosine + FTS hybrid RRF search with savepointed `SET LOCAL hnsw.iterative_scan = 'relaxed_order'` (fallback when unavailable), 3-phase short-transaction SSE streaming releasing DB connections before upstream inference, creator-private conversations, document-scope validation, and clean sentence/word-boundary snippet truncation.
- **Workflows, Notifications, AI Ops & Staging:** Rule engine (`document.uploaded`, `document.extracted`, `validation.failed`, `review.completed`), SSRF-protected HMAC-signed webhook outbox jobs, notifications inbox, evaluation datasets/temperature calibration, runtime Next.js App Router API proxy, and isolated staging Compose (`ports: !reset []`, fail-closed secrets, Caddy TLS).

### PR #1 Stabilization Additions
- **Durable `document.uploaded` Workflow Dispatch (`0006_workflow_exec_dedupe`):**
  - Enqueues `dispatch_workflow_event` at `priority=10` (ahead of `parse_document` at `priority=5`) inside `upload_document` TX2 when active `document.uploaded` rules exist.
  - Enforces per-rule savepoint + unique partial index `uq_workflow_executions_org_dedupe (organization_id, dedupe_key)` so retries never duplicate executions or alerts and downstream workflow failures never roll back uploads.
- **Option A Organization Invitations:**
  - Fixes `MultipleResultsFound` 500 caused by historical expired invitations and serializes concurrent invites with per-`(organization_id, email)` PostgreSQL transaction advisory locks.
  - Computes explicit `status` (`pending` / `accepted` / `revoked` / `expired`), returns `409 Conflict` (`invite_already_pending`) by default on active pending duplicates, and adds an explicit **Revoke & Resend** (`replace_existing=True`) workflow in API and Team UI.
- **Archive & Audit Semantics:**
  - Soft-archiving a document records `document.archived` (rather than `document.deleted`), uses `<Archive />` UI iconography, and keeps `audit_events` retained indefinitely with no automatic audit purge.
- **Auth, Branding, UX & Mobile Polish:**
  - Replaces legacy shield branding with a lightweight translucent teal/cyan glass-document SVG (`DocuCentralLogoMark` / `DocuCentralBrand` in `frontend/src/components/brand/docucentral-logo.tsx`, App Router favicon `frontend/src/app/icon.svg`, and branded multipart HTML emails in `backend/app/auth/email.py`) across the Dashboard sidebar, Login, Registration, Forgot/Reset Password, and Accept Invite pages.
  - Adds `LoginTransitionOverlay` (`frontend/src/components/brand/login-transition-overlay.tsx`) on `/login`: displays the centered glass-document logo and `"Preparing your workspace..."` (`role="status"`, `aria-live="polite"`, `motion-reduce:animate-none`) for ~2s only after backend authentication succeeds, prevents rapid duplicate submissions via `submittingRef`, preserves active org and safe internal return URLs, and never renders on failed logins.
  - Adds reusable keyboard-accessible `<PasswordInput />` visibility toggle on Login, Registration (no Confirm Password field), Forgot/Reset Password, and Settings, plus explicit `"Email is required."` / `"Full name is required."` validation messages.
  - Hardens `extract_client_ip()`, `TRUSTED_PROXY_CIDRS`, and the Next.js proxy boundary: `frontend/src/lib/backend-proxy.ts` strips client-supplied `X-Real-IP` / `X-Forwarded-For` / `Forwarded` headers; `TRUSTED_PROXY_CIDRS` defaults to loopback-only (`["127.0.0.0/8", "::1/128"]`) and is pinned to Caddy's dedicated `edge_proxy` IP (`["172.30.0.2/32"]`) in `docker-compose.staging.yml`; `extract_client_ip()` prefers Caddy-overwritten `X-Real-IP` and walks `X-Forwarded-For` right-to-left only from trusted proxy peers.
  - Fixes `375x812` Review Queue mobile wrapping, hides stale failure banners on finalized reviews, renders neutral `Session ended` styling on expected `401` logout redirects, and disambiguates duplicate organization names via `{org.name} ({org.role} · {org.slug})` while preserving stable slugs on rename.

---

## Architecture Notes
- **Modular Monolith + PostgreSQL Queue:** FastAPI API + dedicated Python worker (`claim_next_jobs` ordered by `priority DESC, run_at ASC, id ASC`) + Next.js 15 App Router frontend + PostgreSQL 18 (`docucentral_review` / test / staging). No Redis, Celery, or microservice split.
- **Audit Retention Policy:** `audit_events` are retained **indefinitely**; `cleanup_expired_auth_and_queue_data` prunes only expired sessions, used/expired password reset tokens, completed/dead queue rows (>90d), and expired idempotency tombstones.

---

## Verification Scope & Known Limitations

### Automated Verification
- **Backend Static & Security Checks:** `ruff format --check` (`105` files), `ruff check`, `mypy app` (`87` source files), `pip-audit` (`0` vulnerabilities), and `alembic upgrade head -> downgrade -1 -> upgrade head` (`0006_workflow_exec_dedupe`).
- **Backend Pytest Suite:** `77 passed, 0 failed, 0 skipped` covering RLS/role escalation, priority queue ordering, durable `document.uploaded` dispatch & idempotency, Option A invites & concurrency, branded HTML email rendering, trusted-proxy rate-limit IP extraction & anti-spoofing, indefinite audit retention, notification isolation, org rename slug stability, and `_clean_snippet_excerpt` boundary truncation.
- **Frontend & Browser E2E:** `eslint .`, `tsc --noEmit`, `vitest run` (`32` unit/component tests across `6` files including Next.js proxy IP-header stripping, glass-document branding, 2s login transition overlay, duplicate-submit protection, and upload form reset), `next build` (`23` routes including `/icon.svg`), and Playwright Chromium E2E (`2 passed`) against the running local stack (lifecycle + PR #1 stabilization + `375x812` mobile overflow check + favicon & login transition overlay).

### Known Limitations & Deferred Work
- **pgvector on Windows Local Host:** Windows native PostgreSQL 18 lacks `vector.control`, so local Windows pytest runs exercise the `embedding_arr` fallback path; real `pgvector` HNSW `iterative_scan` verification runs against `pgvector/pgvector:pg18` in GitHub Actions CI.
- **External Credentials / Paid APIs:** Live external `STORAGE_BACKEND=s3` (AWS S3/R2), live external `EMAIL_PROVIDER=smtp`, and live cloud LLM calls (`AI_PROVIDER=gemini` / `openai`) remain tested via mocked transports (`httpx.MockTransport` / mocked S3) and loopback SMTP in CI/local runs until staging credentials are supplied.
- **Deferred to PR #2 & PR #3:** Enriched Audit Log detail drawer & actor/document resolution, PostgreSQL append-only audit immutability triggers, Personal Activity Log (`/activity`), Org Deactivation lifecycle, Dev Email Outbox Viewer, and AI Audit Assistant are intentionally scoped out of PR #1.
