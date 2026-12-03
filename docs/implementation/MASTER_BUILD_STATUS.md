# DocuCentral — Master End-to-End Build Status

**Branch:** `feature/phase-1-foundation`
**Repository:** https://github.com/KaranDarade/DocuCentral
**Updated:** 2026-12-03

## Stage Tracker

| Stage | Scope | Status | Verification |
| --- | --- | --- | --- |
| Stage 0 | CI Green Baseline (`e93049a`) & Phase 1 Foundation Defect Fixes | Complete | Remote CI run `46846067184` `success`; `docucentral_migrator` + rate-limit + worker/reaper verified |
| Stage 1 | Account Security, Org Invites, Email Port & RBAC Matrix | Complete | Auth profile/password/sessions + org invite tests passed |
| Stage 2 | StorageBackend (`LocalStorageBackend` / `S3StorageBackend`) & `upload_intents` Pipeline | Complete | Two-phase TX1/TX2 + magic-byte MIME + traversal/RLS tests passed |
| Stage 3 | Permissive Document Parsers, OCR & 8 GB Host Benchmark | Complete | `benchmark_parsing.py` peak RSS `158.94 MB` (< 2500 MB budget); parsing tests passed |
| Stage 4 | AI Provider (`Ollama` / Cloud / Deterministic), Classification, Extraction & Validation Engine | Complete | Classification, extraction & deterministic invoice math tests passed |
| Stage 5 | Human-in-the-Loop (HITL) Review Workspace | Complete | Queue claim, side-by-side workspace & field correction diffs verified |
| Stage 6 | Chunking, Custom `pgvector` Hybrid RAG, Citations & Streaming Chat | Complete | Hybrid FTS/dense search + SSE streaming + citation persistence verified |
| Stage 7 | Workflow Automation Rules, Signed Webhooks & Notifications Inbox | Complete | SSRF checks, HMAC signing, workflow triggers & notifications inbox verified |
| Stage 8 | AI Ops, 70/30 Evaluation Harness & Confidence Calibration (ECE / Brier) | Complete | Deterministic 70/30 split, temperature calibration, ECE/Brier & summary verified |
| Stage 9 | Complete Responsive Enterprise UI, Playwright E2E, Docker Worker, CI & Deployment Docs | Complete | 27 backend integration tests, 12 Vitest tests, Playwright E2E & CI checks verified |
| Stage 10 | Production Hardening Remediation (P1/P2 Release Audit Blockers) | Complete | 39 backend Pytest + 14 Vitest + Playwright E2E (incl. preview/download/multi-tab) verified |

## Stage 10 Production Hardening Summary

- **Completed fixes:**
  - **Inline Document Preview & Multi-Tab Download (P1):** Replaced cookie-only `<a href>` / `<iframe src>` with authenticated `apiFetchBlob()` carrying `X-Organization-Id` + `X-Requested-With`, narrowed inline `X-Frame-Options: SAMEORIGIN` + CSP sandbox only for allowlisted preview responses, and preserved global `DENY` everywhere else.
  - **RAG Pool Exhaustion Prevention (P1):** Refactored `stream_conversation_message` (`require_permission_detached`) and `RAGService.stream_answer_events` into 3 short transactions (`TX1a` -> `embed` -> `TX1b` -> upstream LLM stream -> `TX2`), releasing all DB connections before external inference (`pool.checkedout() == 0` under concurrent streams).
  - **Multi-Tenant pgvector HNSW Recall (P1):** Added savepointed `SET LOCAL hnsw.iterative_scan = 'relaxed_order'` (with `hnsw.ef_search` fallback) in `RAGService.hybrid_search` while keeping tenant ACL and soft-delete filters strict.
  - **Docker Compose & Runtime Next.js Proxy (P1):** Forwarded storage, S3, SMTP, AI provider, webhook, `RAG_EMBEDDING_DIM=768`, and `FRONTEND_URL` settings to `backend` and `worker` (zero secrets to `frontend`); replaced build-time `rewrites()` with runtime Next.js App Router proxy reading `BACKEND_INTERNAL_URL`.
  - **Conversation Privacy, Document Scope & RAG Audit (P2):** Enforced creator-private `Conversation.user_id` ownership (`404` + `rag.access_denied` for other tenant members), validated `document_ids` against non-deleted org docs, and emitted privacy-safe `rag.*` audit events.
  - **Large OOXML Archive Validation (P2):** Removed the 10 MB skip via seekable streaming ZIP validation (`validate_ooxml_archive` with entry count, entry/total uncompressed size, ratio, symlink, and traversal guards) in upload ingestion and OOXML parsing.
  - **Genuine Cloud SSE Streaming, Embedding Dim Check & Outbox Webhooks (P2):** Implemented genuine SSE streaming for Gemini & OpenAI (`httpx.MockTransport`-tested), enforced `RAG_EMBEDDING_DIM == 768` across settings/providers/workers, moved `deliver_webhook` out of DB transactions onto `processing_jobs` with SSRF + idempotency + retry handling, fixed `list_document_types` RLS pre-select commit bug, applied calibrated confidence only when a fitted `EvalRun` exists, and added Settings Custom Document Types & AI Ops Gold Example UI controls.
- **Migration changes:** None (existing `0001`–`0005` schema already includes required indexes and `vector(768)` columns).
- **Local Verification Results (Disposable PostgreSQL 18 + pgvector/CI next):**
  - Backend: `ruff check` & `ruff format --check` (`99` files), `mypy` (`85` source files), `pip-audit` (`0` vulnerabilities), Alembic `upgrade` / `downgrade -1` / `upgrade` as `docucentral_migrator`, `pytest -v` (`39/39` passed, `0` warnings). Note: Windows local PostgreSQL 18 lacked `vector.control`, exercising the `embedding_arr` fallback path; real `pgvector/pgvector:pg18` HNSW `iterative_scan` runs in GitHub CI.
  - Frontend: `eslint`, `tsc --noEmit`, Vitest (`5` files, `14/14` passed), `next build`, Playwright Chromium E2E (`1 passed (11.3s)` including inline Blob preview, authenticated download, custom document type creation, and multi-tab org isolation), and `docker compose config --quiet`.
- **Outstanding External Integration Dependencies (Not executed without live credentials/services):**
  - Live external `EMAIL_PROVIDER=smtp` (external mailbox delivery), `STORAGE_BACKEND=s3` (AWS S3/R2/MinIO), and cloud `AI_PROVIDER=gemini` / `openai` remain blocked pending external user credentials and provider selection; verified locally with loopback TCP SMTP, mocked `S3StorageBackend`, and `httpx.MockTransport` SSE tests.

## Live Staging & Integration Validation (2026-12-03)

- **Ollama Live Inference (`qwen3:4b` + `nomic-embed-text:latest`):** Verified live on `http://127.0.0.1:11434` (`OLLAMA_MAX_LOADED_MODELS=1`, `think=False` + `180s` cold-load timeout in `OllamaAIProvider`, `_parse_confidence()` coercion for qualitative `"high"`/`"medium"` LLM outputs). `nomic-embed-text:latest` produced 768-dim vectors (`6.36s` cold / `1.29s` warm). `qwen3:4b` classified invoices, extracted amounts accurately (`subtotal=1250.0`, `tax_amount=112.5`, `total_amount=1362.5`), rejected invalid math via deterministic validation + HITL review routing, and streamed RAG answers + abstention (`2979 MiB` VRAM peak on RTX 3050 4 GB; host RAM `7273.5 MB` used / `826.3 MB` free). Minor 4B string formatting noise observed (`INV-2:2026-8841`, `2026-1:18`).
- **Synthetic Corpus & OCR:** All 10 fixtures verified (clean/multi-page/contract PDFs, DOCX, XLSX, 11 MB valid OOXML, RapidOCR on scanned invoice PDF, plus rejections for malformed PDF, disguised `.exe`, and ZIP bomb).
- **Backup & Restore:** `pg_dump --format=custom` (`175,206` bytes) -> `pg_restore` into fresh database matched all entity counts (`2,12,1,4,8` docs/fields/chunks/messages/audit).
- **Docker Rehearsal Caveat:** `docker compose config --quiet` passed; live container spin-up not forced on host (`7.91 GB` RAM, Docker service stopped) to avoid swap starvation alongside local PostgreSQL & Ollama.

## Remote Staging Readiness & Storage/Embedding Hardening (2026-12-03)

- **S3 Streaming & DB Pool Release:** Refactored `S3StorageBackend.open_stream()` for genuine chunked streaming (`iter_chunks` / `read(chunk_size)` via `asyncio.to_thread` with deterministic `finally` socket/body cleanup) and updated `GET /api/v1/documents/{id}/download` to resolve permissions and document metadata through a short-lived DB session closed before `StreamingResponse` begins streaming.
- **Embedding Consistency & Re-indexing:** Decoupled `EMBEDDING_PROVIDER` from `AI_PROVIDER` via `CompositeAIProvider`, replaced retired `text-embedding-004` with `gemini-embedding-001` (header-based `x-goog-api-key` auth instead of query-string API key), stamped chunk `metadata_json` (`embedding_provider`, `embedding_model`, `embedding_dim`), enforced embedding-space isolation in `RAGService.hybrid_search()`, and added `python -m app.rag.reindex` (`import_all_models()` + tenant-scoped RLS iteration).
- **Coordinated Recovery & Remote Staging Blueprint:** Added `StorageBackend.iter_objects()`, `python -m app.storage.recovery [--verify-checksums]` (streaming SHA-256 checksum, size, missing-object, and orphan reconciliation under strict RLS), `docker-compose.staging.yml` (`ports: !reset []` clearing dev host ports, `>= v2.24.4` Compose requirement, fail-closed secret/provider interpolation, internal-only Postgres/backend/frontend, HTTPS Caddy TLS reverse proxy `deploy/caddy/Caddyfile` exposing ONLY `80`/`443`), `deploy/scripts/check-staging-compose.py`, `deploy/scripts/staging-smoke.sh`, [STAGING_ARCHITECTURE.md](../deployment/STAGING_ARCHITECTURE.md), and updated [PRODUCTION_CHECKLIST.md](../deployment/PRODUCTION_CHECKLIST.md).
- **Verified Local Results (Disposable PostgreSQL 18, Port 55432, 4-Role Least Privilege):**
  - `docker compose config --quiet` (dev), `python deploy/scripts/check-staging-compose.py` (`12` fail-closed vars + ONLY `proxy` ports `80`/`443`), `ruff check` & `ruff format --check` (`102` files), `mypy app` (`87` source files), `pip-audit` (`0` known vulnerabilities).
  - Alembic `upgrade head` -> `downgrade -1` -> `upgrade head` as `docucentral_migrator`, `pytest -v` (`47/47` passed in `49.59s`, including `tests/test_staging_security.py`), plus messy LLM extraction regression test and mock-S3 large/interrupted/error/concurrent stream tests.
  - End-to-end coordinated `pg_dump --format=custom` (`163,908` bytes) + storage tree backup -> fresh DB `pg_restore` -> `app.storage.recovery --verify-checksums` (`healthy: true`) -> restored HTTP `GET /documents/{id}/download?inline=true` (`200 OK`, `X-Frame-Options: SAMEORIGIN`) -> tampered-byte corruption detection (`exit 1`) and `app.rag.reindex` dry-run / `--apply --sequence 1` (`enqueued_jobs: 1`).
