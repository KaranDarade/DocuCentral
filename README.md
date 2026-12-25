# DocuCentral

**Enterprise Document Intelligence & AI-Powered Workflow Automation Platform**

DocuCentral ingests multi-format enterprise documents, parses text and scanned images under bounded memory, classifies and extracts structured fields, enforces deterministic business-rule validation, routes low-confidence or discrepant items to a side-by-side Human-in-the-Loop (HITL) review workspace, indexes documents into a hybrid `pgvector` + PostgreSQL full-text RAG knowledge base with clickable page citations, automates workflows with HMAC-signed SSRF-guarded webhooks, and evaluates/calibrates AI accuracy via a reproducible 70/30 calibration-holdout harness.

## Core Architecture

- **Backend:** FastAPI (`create_app` factory) + SQLAlchemy 2 Async + AsyncPG + PostgreSQL 18 (`pgvector`) + standalone PostgreSQL-backed background worker (`SKIP LOCKED`, leases, fencing tokens, upload-intent reconciler, bounded retention reaper).
- **Database Security:** Four-role PostgreSQL model (`docucentral_migrator`, `docucentral_app`, `docucentral_worker`, `docucentral_queue_definer`), `FORCE ROW LEVEL SECURITY` across all 26 tenant-scoped tables, Argon2id sessions, HttpOnly cookies, and SPA CSRF enforcement.
- **Parsing & OCR (Permissive Licenses Only):** `pypdf`, `pdfplumber`, `python-docx`, `openpyxl`, `python-pptx`, `Pillow`, `pypdfium2`, and lazy `rapidocr-onnxruntime` (MIT / Apache-2.0 / BSD; zero AGPL dependencies). Benchmarked at `158.94 MB` peak RSS on an 8 GB host (`docs/benchmarks/stage3-parsing-benchmark.json`).
- **AI Providers:** Unified `AIProvider` interface supporting local Ollama (`qwen3:4b`, `nomic-embed-text:latest`), Google Gemini, OpenAI, and deterministic offline evaluation/testing.
- **Frontend:** Next.js 15 App Router, React 19, TypeScript strict, Tailwind CSS v4, TanStack Query, Zustand, and Playwright E2E coverage across all platform workspaces (`/overview`, `/documents`, `/reviews`, `/chat`, `/workflows`, `/notifications`, `/activity`, `/ai-ops`, `/team`, `/audit`, `/settings`).

## Quick Start (Docker Compose)

1. Copy `.env.example` to `.env` and adjust credentials if needed.
2. Start PostgreSQL 18 (`pgvector`), API (`docucentral_migrator` auto-migration), Worker, and Frontend:
   ```bash
   docker compose up --build
   ```
3. Open `http://localhost:3000`.

## Local Development Commands

### Backend (`backend/`)
- Lint & format check: `uv run ruff check app tests benchmarks && uv run ruff format --check app tests benchmarks`
- Type check: `uv run mypy app`
- Migrations: `uv run alembic upgrade head`
- Vulnerability scan: `uv run pip-audit`
- Integration suite: `uv run pytest -v`
- Host memory/latency benchmark: `uv run python -m benchmarks.benchmark_parsing`

### Frontend (`frontend/`)
- Lint, typecheck & unit tests: `pnpm lint && pnpm typecheck && pnpm test`
- Production build: `pnpm build`
- End-to-end tests: `pnpm exec playwright test`

## Documentation
- Build Status Ledger: [MASTER_BUILD_STATUS.md](docs/implementation/MASTER_BUILD_STATUS.md)
- Production Runbook: [PRODUCTION_CHECKLIST.md](docs/deployment/PRODUCTION_CHECKLIST.md)
- Stage 3 Host Benchmark: [stage3-parsing-benchmark.json](docs/benchmarks/stage3-parsing-benchmark.json)
- Architecture Decision Records: `docs/adr/`
