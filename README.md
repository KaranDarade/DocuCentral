# DocuCentral

**Enterprise Document Intelligence & AI-Powered Workflow Automation Platform.**

DocuCentral is a B2B platform designed to help organizations upload business documents, extract structured information using AI, validate extracted data against business rules, search across document collections via permission-aware RAG with source citations, and route consequential decisions through human-in-the-loop review workflows.

---

## Implementation Status

- **Phase 1 (Foundation — Implemented on `feature/phase-1-foundation`):**
  - FastAPI modular monolith with structured JSON logging, correlation IDs (`X-Request-ID`), security headers, SPA CSRF protection (`X-Requested-With`), and `/health` + `/health/ready`.
  - Argon2id password hashing (`argon2-cffi`), SHA-256 hashed 256-bit server-side sessions (`7d` absolute / `24h` idle expiry), single-use password reset tokens (`ConsoleEmailProvider` in dev), and multi-organization RBAC (`admin`, `reviewer`, `viewer`).
  - PostgreSQL 4-role security model (`docucentral_migrator`, `docucentral_app`, `docucentral_worker`, and non-login `docucentral_queue_definer`), `FORCE ROW LEVEL SECURITY` with `NULLIF(current_setting(...), '')::uuid`, and 4 `SECURITY DEFINER` queue/reconciler control-plane functions.
  - PostgreSQL-backed job queue (`processing_jobs` + durable `job_idempotency_keys` + `upload_intents`) with `FOR UPDATE SKIP LOCKED`, leases, fencing tokens, exponential backoff, and reaper.
  - Next.js App Router frontend (TypeScript strict mode, Tailwind CSS, TanStack Query, Zustand, React Hook Form + Zod) with authentication flows, organization switcher, overview, team management, audit log, and settings.
  - Docker Compose (`pgvector/pgvector:pg18`, backend, frontend) and GitHub Actions CI.
- **Phases 2–8 (Planned — Not Yet Implemented):**
  - Document upload/preview & parser/OCR benchmarking (Phase 2), structured AI extraction & deterministic validation (Phase 3), split-screen human review (Phase 4), pgvector RAG & citations (Phase 5), workflow automation (Phase 6), AI evaluation/calibration ops (Phase 7), and production hardening (Phase 8).

---

## Repository Structure

```text
DocuCentral/
├── .github/workflows/ci.yml        # GitHub Actions CI (backend + frontend)
├── backend/
│   ├── alembic/                    # Async Alembic migrations (0001_phase1_foundation)
│   ├── app/
│   │   ├── audit/                  # Tenant-scoped audit event logging & API
│   │   ├── auth/                   # Users, sessions, Argon2id, password reset
│   │   ├── core/                   # Config, DB, RLS context, security, middleware, deps
│   │   ├── organizations/          # Orgs, memberships, RBAC permissions
│   │   ├── processing/             # Job queue, idempotency, upload_intents, worker, reaper
│   │   └── main.py                 # FastAPI app factory
│   ├── tests/                      # Pytest suite (auth, RBAC, RLS, roles, queue)
│   ├── Dockerfile
│   ├── Makefile
│   └── pyproject.toml
├── docker/init-roles.sh            # Initializes pgvector & runtime DB roles in Docker
├── docs/adr/                       # Architecture Decision Records (001–007)
├── frontend/
│   ├── src/
│   │   ├── app/(auth)/             # Login, register, forgot-password, reset-password
│   │   ├── app/(dashboard)/        # Protected workspace (overview, team, audit, settings)
│   │   ├── components/             # UI primitives & React Query provider
│   │   ├── lib/                    # Typed API client & Zustand org store
│   │   └── __tests__/              # Vitest unit/component tests
│   ├── Dockerfile
│   └── package.json
├── docker-compose.yml
├── .env.example
└── .gitignore
```

---

## Local Development Setup

### Prerequisites
- Python 3.12 (managed via `uv`)
- Node.js 22+ and `pnpm` 10+
- Docker Desktop (for PostgreSQL with `pgvector`)

### 1. Environment Configuration
Copy `.env.example` to `.env` (never commit `.env`):
```bash
cp .env.example .env
```
Key variables:
- `DATABASE_URL` / `WORKER_DATABASE_URL` / `MIGRATOR_DATABASE_URL`: PostgreSQL DSNs for `docucentral_app`, `docucentral_worker`, and `postgres`/`docucentral_migrator`.
- `SECRET_KEY`: Random string (min 16 chars; 64+ chars in production).
- `SESSION_ABSOLUTE_EXPIRY_HOURS` (`168`), `SESSION_IDLE_EXPIRY_HOURS` (`24`), `SESSION_COOKIE_SECURE` (`false` locally, `true` under HTTPS).
- `EMAIL_PROVIDER`: `console` in local dev (reset links are stored in the dev outbox, never logged).

### 2. Docker Compose (Recommended Full Stack)
```bash
docker compose up --build
```
- PostgreSQL 18 + `pgvector`: `localhost:5432` (512 MB limit, persistent `pgdata` volume)
- Backend API (runs `alembic upgrade head` before `uvicorn`): `http://localhost:8000`
- Frontend: `http://localhost:3000`

> **8 GB RAM Note:** Do not run Ollama or heavy document parsing/OCR workloads simultaneously with Docker + Next.js + IDE on an 8 GB machine.

### 3. Manual Backend & Database Setup
```bash
cd backend
uv sync
uv run alembic upgrade head
uv run uvicorn app.main:app --reload --port 8000
# Optional standalone worker:
uv run python -m app.processing.worker
```

### 4. Manual Frontend Setup
```bash
cd frontend
pnpm install
pnpm dev
```

---

## Testing & Quality Checks

### Backend
```bash
cd backend
uv run ruff check app tests
uv run ruff format --check app tests
uv run mypy app
uv run pytest -v --tb=short
```
*(Integration tests require a running disposable PostgreSQL instance configured via `TEST_ADMIN_DATABASE_URL`, `TEST_APP_DATABASE_URL`, and `TEST_WORKER_DATABASE_URL`.)*

### Frontend
```bash
cd frontend
pnpm lint
pnpm typecheck
pnpm test
pnpm build
```
