# DocuCentral

**Enterprise Document Intelligence & AI-Powered Workflow Automation Platform**

DocuCentral helps teams turn messy files (PDFs, Word documents, spreadsheets, presentations, scans, and text) into structured, checked, searchable data. It reads each uploaded file, pulls out key details, verifies the math and rules, sends uncertain documents to a human reviewer, lets users ask questions with clickable page sources, and can trigger automated follow-up actions.

> **Project Scope:** DocuCentral is a portfolio and interview-demonstration platform built for synthetic documents—not a commercial SaaS product storing real customer records.
>
> **Note on AI Providers:** The code defaults to a built-in `deterministic` offline mode (no external API keys required). The live AWS deployment is configured by its operator to use **Google Gemini** (`AI_PROVIDER=gemini`); live `.env` values are not stored in this repository, so that runtime setting cannot be inspected directly from Git.

---

## Table of Contents

1. [Overview](#1-overview)
2. [Live Demo](#2-live-demo)
3. [User Guide](#3-user-guide)
4. [Tech Stack](#4-tech-stack)
5. [Architecture (C4 Model)](#5-architecture-c4-model)
6. [Document Processing and RAG Chat Flows](#6-document-processing-and-rag-chat-flows)
7. [Frontend](#7-frontend)
8. [Backend and Main API Groups](#8-backend-and-main-api-groups)
9. [Database](#9-database)
10. [Authentication and Session Handling](#10-authentication-and-session-handling)
11. [Security](#11-security)
12. [AI Providers](#12-ai-providers)
13. [File Structure](#13-file-structure)
14. [Local Setup and Environment Variables](#14-local-setup-and-environment-variables)
15. [Testing and CI](#15-testing-and-ci)
16. [AWS Deployment](#16-aws-deployment)
17. [Design Decisions, Known Limitations, and Future Work](#17-design-decisions-known-limitations-and-future-work)
18. [Glossary](#18-glossary)

---

## 1. Overview

### The Problem
Organizations receive invoices, contracts, reports, and scanned forms in many formats. People spend hours copying values into other systems, checking whether totals add up, and searching through folders to answer simple questions. Automated tools often fail silently when they misread a number or hallucinate an answer without citing where it came from.

### The Objective
Provide one workspace that safely ingests documents, extracts structured fields, validates business rules deterministically, brings humans in whenever confidence is low, answers questions only from authorized documents with traceable page citations, and keeps an audit trail of every action.

### Who It Is For
- **Admins** managing organizations, team members, document types, workflows, AI evaluation metrics, and audit logs (including the read-only AI Audit Assistant).
- **Reviewers** uploading documents, checking low-confidence extractions side by side with the original file, and approving or correcting values.
- **Viewers** reading documents, browsing activity/notifications, and chatting with the knowledge base.

### Main Features
- **Multi-tenant organizations** — Separate workspaces where each organization's data is isolated in the database using **Row-Level Security (RLS)** (a database feature that filters rows automatically per tenant).
- **Multi-format document ingestion** — PDF, PNG, JPEG, TIFF, WebP, DOCX, XLSX, PPTX, TXT, CSV, Markdown, and HTML, with **OCR** (Optical Character Recognition, turning scanned images into text).
- **Structured extraction & rule checks** — Classifies each document, pulls out fields (such as vendor, invoice number, subtotal, tax, and total), and runs deterministic validation checks.
- **Human-in-the-Loop (HITL) review** — Sends low-confidence or rule-failing documents to a review queue with side-by-side preview and field correction history.
- **Hybrid RAG chat** — **Retrieval-Augmented Generation (RAG)** answers questions by searching your organization's chunks using both keyword search and **vector search** (matching meaning using numeric embeddings) and returning clickable citations.
- **Workflow automation & notifications** — Configurable rules react to document events, create in-app notifications, and can enqueue signed outbound **webhooks** (HTTP callbacks to another server, disabled by default in staging).
- **AI Ops & evaluation** — Compares extracted outputs against labeled examples using a 70/30 calibration-holdout split and measures confidence calibration.
- **Audit trail & AI Audit Assistant** — Append-only audit events protected by database triggers, plus an Admin-only, read-only natural-language audit helper.

### Demo Video & Screenshots (Placeholders)

> **Demo video:** _[Placeholder: add link or embedded recording of a full upload → review → chat walkthrough]_

| View | Screenshot |
| --- | --- |
| Overview dashboard | _[Placeholder: add screenshot under `docs/images/overview.png`]_ |
| Documents & preview | _[Placeholder: add screenshot under `docs/images/documents.png`]_ |
| Human Review workspace | _[Placeholder: add screenshot under `docs/images/reviews.png`]_ |
| Knowledge Base (RAG chat) | _[Placeholder: add screenshot under `docs/images/chat.png`]_ |
| Audit Log & AI Assistant | _[Placeholder: add screenshot under `docs/images/audit.png`]_ |
| Mobile view (Open PDF fallback) | _[Placeholder: add screenshot under `docs/images/mobile-pdf.png`]_ |

---

## 2. Live Demo

- **URL:** https://docucentral-karan.duckdns.org
- **Availability:** The AWS server runs **on request** to keep hosting costs low, so it may be offline between demonstrations.
- **Accounts:** Fresh deployments start with an empty database and no seeded users. Register an account on `/register` using a standard email domain (note: reserved domains like `.invalid` are rejected by email validation).
- **Data notice:** Upload only synthetic or non-sensitive sample files.

---

## 3. User Guide

No prior technical background is required to use DocuCentral once it is running:

1. **Register an account**
   - Open `/register`, enter your full name, work email, and password (at least 10 characters), and click **Create account**.
   - Later, sign in on `/login`. If you forget your password, click **Forgot password?** on `/login` (requires SMTP email delivery in staging, or the local `/dev/outbox` page during development).
2. **Create an organization**
   - On `/overview`, enter an organization name and click **Create organization**.
   - All documents, chats, rules, and reviews live inside the currently selected organization (shown in the **Active Organization** switcher).
   - Admins can invite teammates on `/team`, who join via `/accept-invite`.
3. **Upload a document**
   - Open **Documents** (`/documents`).
   - Select a file (up to 50 MB by default), optionally add a title, and click **Upload document**.
   - Click the document row to inspect status, extracted pages, and the original file preview. On mobile browsers that cannot render PDFs inside an embedded frame (such as Android Chrome), you will see an **Open PDF** button instead.
4. **Review extracted fields**
   - Wait for the background worker to finish parsing, extracting, and validating the document.
   - Open **Human Review** (`/reviews`) and click **Open workspace** on a pending task.
   - Compare extracted values against the original document, fix any incorrect numbers or fields, and approve/submit your decision. Invalid non-numeric values are rejected with a validation error instead of being silently saved.
5. **Search and chat with your documents**
   - Open **Knowledge Base** (`/chat`).
   - Optionally select specific documents to narrow the scope, create a **New conversation**, and ask a question in plain English.
   - The answer streams in token by token. Click any source badge underneath the answer to open the cited document.
6. **Automate workflows**
   - Open **Workflows** (`/workflows`) to create rules that trigger on document or validation events (for example, creating an in-app alert in **Notifications** (`/notifications`) when validation fails).
   - Outbound HTTP webhooks are configured through the same screen, but are turned off by default (`OUTBOUND_WEBHOOKS_ENABLED=false`) for safe portfolio demos.

---

## 4. Tech Stack

Each tool was chosen to keep the codebase simple enough for a solo developer to maintain and light enough to run on an 8 GB RAM machine.

| Technology | What It Does | Why It Was Chosen |
| --- | --- | --- |
| **Next.js 15** (App Router) & **React 19** | Web frontend, routing, and server-side API proxy (`/api/*`) | Keeps UI and runtime backend proxy together while isolating secrets from browser code. |
| **TypeScript** (strict) & **Tailwind CSS v4** | Type-safe UI code and utility styling | Catches frontend bugs before runtime and speeds up responsive desktop/mobile layout. |
| **TanStack Query** & **Zustand** | Server-data caching/refetching and lightweight client state | Separates API cache state from active organization selection (`useOrgStore`). |
| **FastAPI** (Python 3.12) & **Uvicorn** | REST API server, validation, and **SSE** (Server-Sent Events) streaming | High readability, built-in **OpenAPI** docs in dev, async support, and clean dependency injection. |
| **SQLAlchemy 2 Async** & **AsyncPG** | Database access layer (**ORM**, mapping Python classes to tables) and async Postgres driver | Non-blocking I/O with explicit short-lived transaction control for connection-pool safety. |
| **Alembic** | Versioned database schema migrations | Repeatable upgrades and rollbacks (`0001`–`0008`) run under a dedicated migrator role. |
| **PostgreSQL 18** + **pgvector** | Primary database, vector index, full-text search, and background job queue | One database handles relational data, Row-Level Security, hybrid search, and jobs—no extra Redis or vector DB needed. |
| **Argon2id** (`argon2-cffi`) | One-way password hashing | Modern memory-hard hash recommended for passwords; replaces `passlib` on Python 3.12. |
| **pypdf**, **pdfplumber**, **python-docx**, **openpyxl**, **python-pptx**, **Pillow**, **pypdfium2**, **rapidocr-onnxruntime** | Document text extraction and **OCR** for scanned pages | All use permissive licenses (MIT / Apache-2.0 / BSD; no AGPL) and run under bounded memory. |
| **boto3** / local disk | File storage abstraction (`S3StorageBackend` and `LocalStorageBackend`) | Works with local folders in dev and private AWS S3 with keyless **IAM** role auth in staging. |
| **Google Gemini**, **OpenAI**, **Ollama**, **deterministic** | Interchangeable AI generation and embedding adapters | Same app logic runs offline (`deterministic`), locally (`ollama`), or in the cloud (`gemini`/`openai`). |
| **Docker Compose** & **Caddy 2.9** | Container packaging and automatic HTTPS reverse proxy | Reproducible local and single-host AWS setup with automatic Let's Encrypt TLS certificates. |
| **uv**, **Ruff**, **Mypy**, **pip-audit**, **Pytest**, **pnpm**, **ESLint**, **Vitest**, **Playwright** | Dependency locking, linting, typing, security scanning, and tests | Automates quality checks across backend, frontend, and full browser flows in GitHub Actions. |

---

## 5. Architecture (C4 Model)

The **C4 model** zooms into a system in four steps: **Context** (who uses it), **Container** (running services), **Component** (internal modules), and **Code** (how one key piece is wired).

### Level 1 — System Context

```mermaid
flowchart LR
  User["User (Admin / Reviewer / Viewer)"]
  DC["DocuCentral Platform"]
  AI["AI Provider (Gemini / OpenAI / Ollama)"]
  S3["Object Storage (AWS S3 or Local Disk)"]
  SMTP["SMTP Email Server (Optional)"]
  WH["Webhook Endpoint (Disabled by Default)"]

  User -->|Uses web UI over HTTPS| DC
  DC -->|Extracts, embeds, answers| AI
  DC -->|Stores and streams files| S3
  DC -->|Sends reset and invite emails| SMTP
  DC -->|Signed events if enabled| WH
```

Users interact only with DocuCentral in their browser. Behind the scenes, DocuCentral stores uploaded files in object storage (S3 or local disk), calls an AI provider when configured (default is offline `deterministic` mode), optionally sends emails over SMTP, and can send signed webhooks when explicitly enabled.

### Level 2 — Container Diagram

```mermaid
flowchart TB
  Browser["Web Browser"]
  Caddy["Caddy Proxy (Ports 80/443, TLS)"]
  Frontend["Next.js 15 Frontend (Port 3000)"]
  API["FastAPI Backend API (Port 8000)"]
  Worker["Background Worker (Python)"]
  DB["PostgreSQL 18 + pgvector (Port 5432)"]
  Store["Local Disk or AWS S3"]

  Browser -->|HTTPS| Caddy
  Caddy -->|"/api/* and /health*"| API
  Caddy -->|"All page routes"| Frontend
  Frontend -->|Proxies /api/* in dev/local| API
  API -->|docucentral_app role| DB
  Worker -->|docucentral_worker role| DB
  API -->|Stream uploads/downloads| Store
  Worker -->|Read bytes & reconcile| Store
```

In staging/AWS, Caddy is the only service exposed to the internet. It routes page requests to Next.js and API/health requests directly to FastAPI. Both the API server and the separate background worker share PostgreSQL (each using its own restricted database role) and object storage.

### Level 3 — Component Diagram (Backend Modular Monolith)

```mermaid
flowchart LR
  Routers["API Routers (/api/v1/*)"]
  Core["core (config, db, middleware, security)"]
  Auth["auth & organizations"]
  Ingest["documents & storage"]
  Pipeline["processing (queue, worker, reaper)"]
  ParseAI["parsing, extraction, ai"]
  Review["reviews"]
  RAG["rag (chunking, search, chat)"]
  Ops["workflows, notifications, eval, audit"]

  Routers --> Core
  Routers --> Auth
  Routers --> Ingest
  Routers --> Review
  Routers --> RAG
  Routers --> Ops
  Ingest --> Pipeline
  Pipeline --> ParseAI
  Pipeline --> RAG
  Pipeline --> Ops
  ParseAI --> Review
```

The backend is a **modular monolith**—one codebase organized into 15 focused packages under `backend/app/` rather than separate microservices. HTTP routers delegate to services and repositories, while heavy work (parsing, OCR, AI extraction, indexing, webhooks) runs asynchronously through the `processing` package.

### Level 4 — Code Diagram (`AIProvider` Abstraction & Composition)

```mermaid
classDiagram
  class AIProvider {
    <<Protocol>>
    +provider_name: str
    +model_name: str
    +generate_json()
    +stream_with_usage()
    +embed_texts()
  }
  class DeterministicAIProvider
  class OllamaAIProvider
  class GeminiAIProvider
  class OpenAIProvider
  class CompositeAIProvider {
    +chat_provider: AIProvider
    +embed_provider: AIProvider
  }

  AIProvider <|.. DeterministicAIProvider
  AIProvider <|.. OllamaAIProvider
  AIProvider <|.. GeminiAIProvider
  AIProvider <|.. OpenAIProvider
  AIProvider <|.. CompositeAIProvider
  CompositeAIProvider --> AIProvider : delegates chat and embed
```

Every AI call goes through the `AIProvider` protocol in `backend/app/ai/providers.py`. `get_ai_provider()` returns either one provider or a `CompositeAIProvider` so chat generation (`AI_PROVIDER`) and vector embeddings (`EMBEDDING_PROVIDER`) can be swapped independently without changing business logic.

---

## 6. Document Processing and RAG Chat Flows

### Document Processing Flow

```mermaid
flowchart TD
  U["1. Upload file (POST /api/v1/documents)"] --> T1["2. TX1: Save upload_intent & stream to staging"]
  T1 --> V["3. Verify MIME magic bytes, size & OOXML safety"]
  V --> P["4. Promote file to final storage key"]
  P --> T2["5. TX2: Insert document + enqueue parse_document"]
  T2 --> W1["6. Worker: parse_document (text + optional OCR)"]
  W1 --> W2["7. Worker: classify_extract + deterministic rules"]
  W2 --> R{"Needs review?"}
  R -->|Yes| HR["Create HITL review_task"]
  R -->|No| OK["Mark validated"]
  W2 --> W3["8. Worker: index_document (chunks + 768-dim embeddings)"]
```

Because PostgreSQL and object storage cannot share one transaction, uploads use a two-phase **upload intent** lifecycle: the file is staged and validated before creating the `documents` row, and any orphaned staging file is cleaned up later by the background reconciler. Once queued, the worker runs parsing, extraction/validation, and RAG indexing as separate fenced jobs—releasing the database connection while slow parsing or external AI calls run.

### RAG Chat Flow

```mermaid
flowchart LR
  Q["User Question"] --> TX1["TX1a: Verify access & save user message"]
  TX1 --> Emb["Call AI provider: embed_texts()"]
  Emb --> TX2["TX1b: Hybrid search (vector + FTS + RRF)"]
  TX2 --> Hit{"Any matching chunks?"}
  Hit -->|No| Abstain["Return deterministic abstention (skip LLM)"]
  Hit -->|Yes| LLM["Stream answer over SSE (DB connection released)"]
  LLM --> Val["Validate [n]/[Cn] citations & save assistant message"]
```

Chat requests use **three short database transactions** instead of holding a connection open while an AI model streams its answer. Hybrid search combines **cosine vector similarity** (`pgvector` HNSW index, or `embedding_arr` fallback if `pgvector` is absent locally) with PostgreSQL **full-text search** (`tsvector` + GIN index) using **Reciprocal Rank Fusion (RRF)**—weighting full-text slightly higher (`1.2 / (60 + rank)` vs. `1.0 / (60 + rank)`). If no chunk matches, the system skips the LLM call completely and records `generation_skipped: true`.

---

## 7. Frontend

The frontend is a Next.js 15 App Router application under `frontend/src/`.

- **App Routes (20 pages):**
  - **Public & Auth:** `/` (redirects/entry), `/login`, `/register`, `/forgot-password`, `/reset-password`, `/accept-invite`
  - **Workspace:** `/overview`, `/documents`, `/documents/[id]`, `/reviews`, `/reviews/[id]`, `/chat`, `/workflows`, `/notifications`, `/activity`, `/ai-ops`, `/team`, `/audit` (Admin-only), `/settings`
  - **Local Dev Only:** `/dev/outbox` (inspects `EMAIL_PROVIDER=console` emails when enabled)
- **API Proxy:** `frontend/src/app/api/[...path]/route.ts` and `frontend/src/lib/backend-proxy.ts` forward browser `/api/*` requests to `BACKEND_INTERNAL_URL` at runtime (not baked in at build time), keeping internal hostnames out of client bundles.
- **State & Networking:** `frontend/src/lib/api-client.ts` attaches `X-Requested-With: XMLHttpRequest` (CSRF guard) and `X-Organization-Id` (active org from Zustand `useOrgStore`) to requests, including authenticated Blob fetches for inline document previews and downloads.
- **Tab-Session Handling:** `frontend/src/lib/tab-session.ts` tracks active browser tabs via `sessionStorage` and `BroadcastChannel` so closing all tabs requires signing in again, and logging out (or revoking the current/all sessions) logs out sibling tabs consistently.
- **Mobile PDF Preview Fallback:** `frontend/src/components/documents/document-file-preview.tsx` checks `navigator.pdfViewerEnabled === false` (for example on Android Chrome) and replaces the `<iframe>` with an **Open PDF** button that downloads/opens the file directly, while keeping desktop `<iframe>` and image `<img>` previews unchanged.
- **Security Headers:** `frontend/src/lib/security-headers.ts` applies a strict **Content-Security-Policy (CSP)**, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy`, and `Permissions-Policy` to non-`/api/*` routes so document downloads can serve their own `SAMEORIGIN` + sandbox headers.

---

## 8. Backend and Main API Groups

FastAPI is constructed in `backend/app/main.py` via `create_app()`. Middleware executes in this incoming order:

1. `RequestIDAndLoggingMiddleware` — validates or generates `X-Request-ID` for structured logging.
2. `CORSMiddleware` — allows configured origins with credentials.
3. `SecurityHeadersMiddleware` — sets API security headers (including HSTS when `SESSION_COOKIE_SECURE=true`).
4. `CSRFSPAHeaderMiddleware` — requires `X-Requested-With` on state-changing requests.
5. `MaxBodySizeMiddleware` — enforces 1 MiB default body limit and 50 MiB + 1 MiB framing overhead on `POST /api/v1/documents`.

Interactive docs (`/docs`, `/redoc`, `/openapi.json`) are enabled locally and disabled automatically when `APP_ENV` is `production`, `prod`, `staging`, or `stage`.

- **Health endpoints:** `GET /health` (liveness) and `GET /health/ready` (readiness, checks DB connectivity with a 3-second timeout).

<details>
<summary><strong>Main API Route Groups (all prefixed with <code>/api/v1</code>)</strong></summary>

| Group | Prefix / Routes | Purpose |
| --- | --- | --- |
| **Auth** | `/auth/*` | Register, login, logout, logout-all, profile (`/me`), password change, sessions list/revoke, `switch-org`, password reset request/confirm |
| **Organizations** | `/organizations/*` | Create/list/update orgs, deactivated list, invites preview/accept/manage, member list/add/update/remove, deactivate/restore lifecycle |
| **Documents** | `/documents/*` | List, upload (`POST`), detail, patch metadata, soft-delete/archive (`DELETE`), parsed pages, inline/attachment download, reprocess |
| **Extraction & AI Runs** | `/document-types`, `/documents/{id}/extraction`, `/ai/runs` | Custom/built-in document schemas, extracted fields, validation results, AI telemetry |
| **Human Reviews** | `/reviews/*` | Queue list, workspace detail, claim task, submit decision with schema validation |
| **RAG & Chat** | `/rag/search`, `/conversations/*` | Hybrid search, creator-private conversations, SSE answer streaming (`/messages/stream`) |
| **Workflows** | `/workflows/*` | CRUD workflow rules, executions history, webhook delivery log |
| **Notifications** | `/notifications/*` | In-app notifications list, mark read/read-all, preferences |
| **AI Ops & Eval** | `/eval/datasets/*`, `/eval/runs`, `/ai-ops/summary` | Gold datasets/examples, sync from human reviews, 70/30 calibration runs, summary metrics |
| **Jobs** | `/jobs/*` | Processing job list, queue health, enqueue, replay dead/failed jobs |
| **Audit & AI Assistant** | `/audit/*` | Admin audit events, personal `/activity`, read-only `/assistant/suggestions` and `/assistant/query` |
| **Dev Outbox** | `/dev/outbox/*` | Mounted only when `is_dev_outbox_enabled()` is true (never in staging/production) |

</details>

---

## 9. Database

DocuCentral uses **PostgreSQL 18** with the **pgvector** extension. If `pgvector` is not installed in a local Windows setup, the code falls back to an `embedding_arr` `DOUBLE PRECISION[]` column so development still works; Docker and CI run `pgvector/pgvector:pg18`.

### Main Entities (ER Diagram)

```mermaid
erDiagram
  users ||--o{ sessions : has
  users ||--o{ organization_members : joins
  organizations ||--o{ organization_members : has
  organizations ||--o{ documents : owns
  documents ||--o{ document_versions : versions
  documents ||--o{ document_pages : parses
  documents ||--o{ document_chunks : embeds
  documents ||--o{ extracted_fields : extracts
  documents ||--o{ review_tasks : triggers
  conversations ||--o{ conversation_messages : contains
  organizations ||--o{ processing_jobs : queues
  organizations ||--o{ audit_events : logs
```

Every tenant-owned table carries `organization_id`. Across the platform, migrations define **26 `FORCE ROW LEVEL SECURITY` tenant-scoped tables** (including `documents`, `document_versions`, `document_pages`, `document_chunks`, `extracted_fields`, `validation_results`, `ai_runs`, `review_tasks`, `review_decisions`, `conversations`, `conversation_messages`, `workflow_rules`, `workflow_executions`, `webhook_deliveries`, `notifications`, `notification_preferences`, `eval_datasets`, `eval_examples`, `eval_runs`, `processing_jobs`, `job_idempotency_keys`, `upload_intents`, `organization_members`, `organization_invites`, `organization_execution_leases`, and `audit_events`).

### Four-Role PostgreSQL Security Model

| Role | Can Log In? | Purpose |
| --- | :---: | --- |
| `docucentral_migrator` | Yes | Runs Alembic schema migrations only. Never used by the running API or worker. |
| `docucentral_app` | Yes | Used by FastAPI. Subject to `FORCE ROW LEVEL SECURITY` on every tenant table. |
| `docucentral_worker` | Yes | Used by the background worker. Subject to RLS; claims jobs through `SECURITY DEFINER` functions. |
| `docucentral_queue_definer` | No | `NOLOGIN` owner of the **6 `SECURITY DEFINER` control-plane functions** (such as `claim_next_jobs` and `reap_expired_jobs`). |

Before running tenant queries, each transaction executes `SET LOCAL app.current_org_id` (`set_config(..., true)`). Because `SET LOCAL` expires automatically when the transaction ends, a pooled database connection can never leak one organization's context into another request.

<details>
<summary><strong>Alembic Migrations (<code>0001</code>–<code>0008</code>) and Control-Plane Functions</strong></summary>

- `0001_phase1_foundation.py` — Users, sessions, password reset tokens, organizations, members, audit events, processing jobs, idempotency keys, initial 4 RLS tables, conditional `CREATE EXTENSION vector`.
- `0002_stage0_stage1_foundation_invites.py` — Organization invites + RLS.
- `0003_documents_storage.py` — `documents`, `document_versions`, `upload_intents` + RLS.
- `0004_ai_extraction_reviews.py` — `document_pages`, `document_types`, `ai_runs`, `extracted_fields`, `validation_results`, `review_tasks`, `review_decisions` + RLS.
- `0005_rag_workflows_eval.py` — `document_chunks` (`vector(768)` + HNSW cosine index + `tsvector` GIN index), `conversations`, `conversation_messages`, workflows, webhooks, notifications, eval tables + RLS.
- `0006_workflow_exec_dedupe.py` — Workflow execution deduplication.
- `0007_audit_immutability_org_lifecycle.py` — `audit_events` immutability triggers, `organization_execution_leases` + RLS, org-lifecycle updates to control-plane functions.
- `0008_audit_assistant_lease_kind.py` — Adds `audit_assistant` to `ck_org_execution_leases_kind` so org deactivation drains active AI Audit Assistant requests cleanly.

**6 `SECURITY DEFINER` control-plane functions** (owned by `docucentral_queue_definer`):
`claim_next_jobs`, `reap_expired_jobs`, `claim_expired_upload_intents`, `reap_stuck_upload_intents`, `cleanup_expired_auth_and_queue_data`, `resolve_organization_invite`.

</details>

---

## 10. Authentication and Session Handling

Passwords are hashed with **Argon2id**. Sessions use 256-bit random tokens sent as an `HttpOnly; SameSite=Lax` cookie (`docucentral_session`, with `Secure` enforced in staging/production). Only the **SHA-256 hash** of the session token is stored in the `sessions` table. Sessions expire after **7 days absolute** or **24 hours idle** (idle timestamps are updated at most once every 5 minutes).

### Login and Authenticated Request Flow

```mermaid
sequenceDiagram
  participant B as Browser
  participant A as FastAPI API
  participant D as PostgreSQL

  B->>A: POST /api/v1/auth/login (email, password, X-Requested-With)
  A->>D: Fetch user & verify Argon2id hash
  A->>D: Lock org lifecycle + membership, re-check user FOR UPDATE
  A->>D: Insert SHA-256 session hash
  A-->>B: 200 OK + Set-Cookie: docucentral_session (HttpOnly)
  B->>A: GET /api/v1/documents (Cookie + X-Organization-Id)
  A->>D: Validate session & org membership, SET LOCAL app.current_org_id
  D-->>A: Only rows for active organization
  A-->>B: 200 OK (documents)
```

### Password Reset Flow (Anti-Enumeration)

```mermaid
sequenceDiagram
  participant B as Browser
  participant A as FastAPI API
  participant D as PostgreSQL
  participant E as Email Provider

  B->>A: POST /api/v1/auth/password-reset/request (email)
  A->>D: Lock user if exists, invalidate old tokens, save new hashed token
  A->>E: Dispatch email after commit (SMTP or console outbox)
  A-->>B: Same generic 200 response (even if missing or SMTP fails)
  B->>A: POST /api/v1/auth/password-reset/confirm (token, new_password)
  A->>D: Verify single-use TTL token, update Argon2id hash, revoke sessions
  A-->>B: 200 OK
```

Whether an email address exists, is inactive, or SMTP fails, the public reset-request endpoint returns the same generic HTTP 200 response so attackers cannot discover registered accounts.

---

## 11. Security

DocuCentral uses layered defenses so one mistake does not expose data:

- **Role-Based Access Control (RBAC):** Defined in `backend/app/organizations/permissions.py`:

| Permission | `admin` | `reviewer` | `viewer` |
| --- | :---: | :---: | :---: |
| `org:read`, `jobs:read`, `documents:read` | Yes | Yes | Yes |
| `documents:write`, `documents:review`, `jobs:reprocess` | Yes | Yes | No |
| `org:update`, `org:manage_members`, `audit:read` | Yes | No | No |

- **Tenant isolation:** Every API query verifies organization membership before setting `SET LOCAL app.current_org_id`, backed by `FORCE ROW LEVEL SECURITY` on 26 tables. Conversations are additionally scoped to their creator (`404` for other members in the same org).
- **Upload safety:** Checks filename sanitization, allowed MIME types (PDF, PNG/JPEG/TIFF/WebP, DOCX/XLSX/PPTX, TXT/CSV/MD/HTML), magic-byte content sniffing, 50 MB default upload cap, 200 PDF pages, 25M image pixels, 50 TIFF frames, 2M extracted chars, and streaming **OOXML** ZIP checks (max 10,000 entries, 100 MB per entry, 250 MB total uncompressed, compression-ratio bomb checks, macro rejection, path-traversal checks).
- **Outbound SSRF & webhook protection:** `OUTBOUND_WEBHOOKS_ENABLED=false` and `WEBHOOK_ALLOW_PRIVATE_IPS=false` by default. When enabled, `backend/app/workflows/ssrf.py` and `PinnedIPTransport` block private, loopback, CGNAT, NAT64, and IPv4-mapped IPv6 targets, pin connections to the validated IP (preventing DNS rebinding), disable redirects and proxy env overrides, and enforce bounded DNS pools and a 15-second delivery deadline.
- **HTTP security headers:** Next.js sets strict CSP (`default-src 'self'`, `frame-ancestors 'none'`, `object-src 'none'`, no `'unsafe-eval'` in production), `X-Frame-Options: DENY`, `nosniff`, `Referrer-Policy`, and `Permissions-Policy`. Inline document preview downloads narrowly return `X-Frame-Options: SAMEORIGIN` and a `sandbox` CSP.
- **Audit immutability & secrets:** Database triggers prevent editing/deleting `audit_events`. Production config fails closed if `SECRET_KEY` or DB passwords are weak, missing, or use dev defaults, if `DEBUG=true`, or if `SESSION_COOKIE_SECURE=false`. No credentials or `.env` files are committed to Git; AWS staging uses keyless EC2 IAM instance-profile auth for S3.
- **IMDSv2 firewalling on AWS:** Persistent `DOCUCENTRAL-IMDS` / `DOCUCENTRAL-IMDS6` rules block `db`, `frontend`, and `proxy` containers from reaching the EC2 metadata service (`169.254.169.254` / `fd00:ec2::254`).

---

## 12. AI Providers

All AI tasks use the provider abstraction in `backend/app/ai/providers.py`, configured via `AI_PROVIDER` and optional `EMBEDDING_PROVIDER` (which defaults to `AI_PROVIDER`):

| Provider | Default Chat Model | Default Embedding Model | Notes |
| --- | --- | --- | --- |
| **`deterministic`** *(code default)* | Built-in offline rules | Built-in 768-dim hash vectors | Zero network calls or API keys; used in tests, CI, and offline demos. |
| **`gemini`** *(live deployment)* | `gemini-3.1-flash-lite` | `gemini-embedding-001` (768-dim) | REST adapter using `x-goog-api-key` header and genuine SSE streaming; requires `GEMINI_API_KEY`. |
| **`openai`** | `gpt-4o-mini` | `text-embedding-3-small` | REST adapter with SSE streaming; requires `OPENAI_API_KEY`. |
| **`ollama`** | `qwen3:4b` | `nomic-embed-text:latest` | Local model runner; historically verified locally on an 8 GB host (`qwen3:4b` + `nomic-embed-text`). |

- **Embedding space safety:** Every chunk records `embedding_provider`, `embedding_model`, and `embedding_dim` (`768` required) in `metadata_json`, and hybrid search filters strictly to the active embedding space. When switching embedding providers, run `python -m app.rag.reindex` to re-index cleanly.
- **AI Audit Assistant gate:** Even when `AI_PROVIDER` is a cloud model, the Admin-only AI Audit Assistant refuses to send audit summaries to external AI providers unless `AUDIT_ASSISTANT_ALLOW_EXTERNAL_AI=true` is explicitly set.

---

## 13. File Structure

```text
DocuCentral/
├── .env.example                 # Template of environment variable names (no real secrets)
├── .github/workflows/ci.yml     # GitHub Actions: backend, frontend, and Playwright E2E jobs
├── docker-compose.yml           # Local development stack (Postgres 18 + pgvector, API, worker, UI)
├── docker-compose.staging.yml   # Generic staging overlay (Caddy TLS proxy, internal-only DB/API/UI)
├── docker-compose.aws.yml       # AWS single-host overlay (S3 IAM, 6 GiB container caps, fixed subnets)
├── docker/init-roles.sh         # Creates pgvector extension and 4 least-privilege Postgres roles
├── backend/
│   ├── alembic/versions/        # Schema migrations 0001–0008
│   ├── app/
│   │   ├── ai/                  # AIProvider protocol & deterministic/Ollama/Gemini/OpenAI adapters
│   │   ├── audit/               # Immutable audit log, activity feed, AI Audit Assistant
│   │   ├── auth/                # Sessions, Argon2id, password reset, SMTP/console email, dev outbox
│   │   ├── core/                # Config, database/RLS helpers, middleware, rate limit, security
│   │   ├── documents/           # Upload intents, MIME/OOXML checks, document CRUD & streaming download
│   │   ├── eval/                # 70/30 evaluation datasets, ECE/Brier calibration, AI Ops summary
│   │   ├── extraction/          # Document types, classification, extraction, deterministic validation
│   │   ├── notifications/       # In-app notifications and preferences
│   │   ├── organizations/       # Orgs, memberships, RBAC permissions, invites, deactivation lifecycle
│   │   ├── parsing/             # Permissive parsers + lazy RapidOCR pipeline
│   │   ├── processing/          # SKIP LOCKED job queue, fenced worker, reaper, retention cleanup
│   │   ├── rag/                 # Chunker, hybrid pgvector/FTS search, SSE chat, reindex CLI
│   │   ├── reviews/             # HITL review queue, workspace, schema-validated decisions
│   │   ├── storage/             # LocalStorageBackend, S3StorageBackend, recovery checksum CLI
│   │   └── workflows/           # Workflow rules, HMAC webhooks, SSRF protection
│   ├── benchmarks/              # Memory/latency parsing benchmark script
│   ├── tests/                   # 24 pytest integration/unit/security test files
│   └── pyproject.toml           # Python 3.12 dependencies, Ruff, Mypy, Pytest config
├── frontend/
│   ├── e2e/                     # 3 Playwright specs (docucentral, password-reset, responsive)
│   └── src/
│       ├── app/                 # Next.js 15 App Router pages & /api/[...path] runtime proxy
│       ├── components/          # UI primitives, DocumentFilePreview, Audit Assistant, branding
│       ├── lib/                 # api-client, backend-proxy, security-headers, tab-session, org store
│       └── __tests__/           # 12 Vitest unit/component test files
├── deploy/
│   ├── aws/cloudformation-staging.yaml
│   ├── caddy/Caddyfile
│   └── scripts/                 # EC2 bootstrap, compose checks, smoke test, S3 backup & restore
└── docs/
    ├── adr/                     # Architecture Decision Records 001–007
    ├── benchmarks/              # Recorded parsing RSS/latency benchmark JSON
    ├── deployment/              # AWS staging runbook, generic staging architecture, prod checklist
    └── implementation/          # Master build status & PR history
```

---

## 14. Local Setup and Environment Variables

### Option A — Quick Start with Docker Compose
1. Copy `.env.example` to `.env` (replace placeholder values if needed for local use).
2. Start all services (PostgreSQL 18 + `pgvector`, API with migrations, background worker, and frontend):
   ```bash
   docker compose up --build
   ```
3. Open `http://localhost:3000`.
4. To inspect local password-reset or invite emails when `EMAIL_PROVIDER=console`, open `http://localhost:3000/dev/outbox`.

### Option B — Run Backend & Frontend Directly
- **Backend (`backend/`, Python 3.12 + `uv`):**
  ```bash
  uv sync --frozen
  uv run alembic upgrade head
  uv run uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000
  # In a second terminal:
  uv run python -m app.processing.worker
  ```
- **Frontend (`frontend/`, Node 22 + `pnpm`):**
  ```bash
  pnpm install --frozen-lockfile
  pnpm dev
  ```

<details>
<summary><strong>Environment Variable Names (no values or secrets)</strong></summary>

- **Core & URLs:** `APP_ENV`, `DEBUG`, `SECRET_KEY`, `CORS_ORIGINS`, `FRONTEND_URL`, `BACKEND_INTERNAL_URL`, `STAGING_DOMAIN` (staging/AWS)
- **Database:** `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `MIGRATOR_DB_PASSWORD`, `APP_DB_PASSWORD`, `WORKER_DB_PASSWORD`, `DATABASE_URL`, `WORKER_DATABASE_URL`, `MIGRATOR_DATABASE_URL`
- **Cookies & Proxy:** `SESSION_COOKIE_SECURE`, `TRUST_PROXY_HEADERS`, `TRUSTED_PROXY_CIDRS`
- **Storage:** `STORAGE_BACKEND`, `LOCAL_STORAGE_DIR`, `S3_BUCKET`, `S3_REGION`, `S3_ENDPOINT_URL`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`
- **AI & Embeddings:** `AI_PROVIDER`, `EMBEDDING_PROVIDER`, `OLLAMA_BASE_URL`, `OLLAMA_CHAT_MODEL`, `OLLAMA_EMBED_MODEL`, `GEMINI_API_KEY`, `GEMINI_CHAT_MODEL`, `GEMINI_EMBED_MODEL`, `OPENAI_API_KEY`, `OPENAI_CHAT_MODEL`, `OPENAI_EMBED_MODEL`, `RAG_EMBEDDING_DIM`
- **Worker, Lifecycle & Webhooks:** `WORKER_ID`, `WORKER_MAX_CONCURRENT_JOBS`, `WORKER_LEASE_SECONDS`, `WORKER_POLL_INTERVAL_SECONDS`, `WORKER_REAPER_INTERVAL_SECONDS`, `ORG_DEACTIVATION_DRAIN_TIMEOUT_SECONDS`, `ORG_EXECUTION_LEASE_TTL_SECONDS`, `OUTBOUND_WEBHOOKS_ENABLED`, `WEBHOOK_ALLOW_PRIVATE_IPS`, `WEBHOOK_DNS_TIMEOUT_SECONDS`, `WEBHOOK_DNS_MAX_CONCURRENCY`
- **AI Audit Assistant:** `AUDIT_ASSISTANT_ALLOW_EXTERNAL_AI`, `AUDIT_ASSISTANT_TRUSTED_OLLAMA_HOSTS`, `AUDIT_ASSISTANT_TRUSTED_OLLAMA_CIDRS`, `AUDIT_ASSISTANT_RATE_LIMIT_MAX_REQUESTS`, `AUDIT_ASSISTANT_RATE_LIMIT_WINDOW_SECONDS`, `AUDIT_ASSISTANT_TIMEOUT_SECONDS`, `AUDIT_ASSISTANT_DNS_TIMEOUT_SECONDS`, `AUDIT_ASSISTANT_DNS_MAX_CONCURRENCY`, `AUDIT_ASSISTANT_MAX_LOOKBACK_DAYS`, `AUDIT_ASSISTANT_HARD_MAX_LOOKBACK_DAYS`
- **Email & Dev Outbox:** `EMAIL_PROVIDER`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM_EMAIL`, `SMTP_USE_TLS`, `DEV_OUTBOX_PROXY_SECRET`, `DEV_OUTBOX_TRUSTED_CIDRS`

</details>

---

## 15. Testing and CI

GitHub Actions (`.github/workflows/ci.yml`) runs three jobs on pushes to `main` / `feature/**` and pull requests to `main`:

1. **`backend`** — Uses `pgvector/pgvector:pg18`, provisions all 4 least-privilege roles, runs `ruff check`, `ruff format --check`, `mypy app` (strict), Alembic `upgrade head` → `downgrade -1` → `upgrade head`, `pytest -v` (`24` test files / `174` `def test_` functions before parametrization), `--no-dev` import checks (direct and Docker image), and `pip-audit`.
2. **`frontend`** — Runs `eslint .`, `tsc --noEmit`, `vitest run` (`12` test files; `65` tests observed in the PR #13 run), and `next build`.
3. **`e2e`** — Validates `docker compose config --quiet` and `deploy/scripts/check-staging-compose.py`, starts FastAPI + background worker + standalone Next.js against `pgvector/pgvector:pg18`, and runs Playwright Chromium across `3` spec files (`10` `test(...)` blocks):
   - `frontend/e2e/docucentral.spec.ts` (full workflow, stabilization, audit/activity, AI Audit Assistant, security headers/CSP, PDF `<iframe>` with `pdfViewerEnabled = true`, and **Open PDF** fallback with `pdfViewerEnabled = false`)
   - `frontend/e2e/password-reset.spec.ts`
   - `frontend/e2e/responsive.spec.ts`

```bash
# Backend checks (from backend/)
uv run ruff check app tests benchmarks && uv run ruff format --check app tests benchmarks
uv run mypy app
uv run pytest -v

# Frontend checks (from frontend/)
pnpm lint && pnpm typecheck && pnpm test
pnpm build
pnpm exec playwright test
```

> **Note on dependency audit:** CI currently passes `--ignore-vuln CVE-2026-137940` for Pillow `13.0.0` because the advisory affects only `PIL.ImageMath` (which DocuCentral does not import) and targets Pillow `13.1.0`. Remove that flag once Pillow `13.1.0` is released.

### Recorded Parsing Benchmark
From `docs/benchmarks/stage3-parsing-benchmark.json` (run on a `7.91 GB` RAM host, `baseline_rss_mb: 77.41`):
- Peak RSS across all 6 synthetic test cases (text, DOCX, XLSX, PPTX, 10-page blank vector PDF, 3-page scanned PDF with RapidOCR): **`158.94 MB`** (well under the `2500 MB` budget).
- These numbers come from a historical local run, not a live AWS container measurement.

---

## 16. AWS Deployment

The single-host AWS Free Plan setup lives in `deploy/aws/cloudformation-staging.yaml`, `docker-compose.staging.yml`, `docker-compose.aws.yml`, and `deploy/scripts/`. Detailed steps are in [AWS_FREE_PLAN_STAGING.md](docs/deployment/AWS_FREE_PLAN_STAGING.md).

### Deployment Diagram

```mermaid
flowchart TB
  User["Internet User"] -->|HTTPS 443 / HTTP 80| SG["Security Group (80 & 443 only, no SSH)"]
  subgraph EC2["EC2 Instance (Ubuntu 24.04, ap-southeast-2, SSM Access)"]
    Proxy["Caddy Proxy (256M)"]
    FE["Next.js Frontend (768M)"]
    BE["FastAPI Backend (1536M)"]
    WK["Worker (2048M, conc=1)"]
    DB["PostgreSQL 18 + pgvector (1536M)"]
    FW["DOCUCENTRAL-IMDS Firewall"]
  end
  S3["Private S3 Bucket (SSE-S3, Versioned, Keyless IAM)"]

  SG --> Proxy
  Proxy --> FE
  Proxy --> BE
  BE --> DB
  WK --> DB
  BE -->|"IAM Instance Profile"| S3
  WK -->|"IAM Instance Profile"| S3
  EC2 -.->|"SSM Session Manager"| Admin["Operator"]
```

Container memory limits total **6,144 MiB (6.0 GiB)** across the 5 containers—these are configured cgroup limits, not a guaranteed runtime capacity figure. Images are built sequentially (`backend`, `worker`, `frontend`) to avoid running out of memory during builds.

### Start and Stop
- **Start:** Start the EC2 instance in the AWS Console (`ap-southeast-2`). On boot, `docucentral-duckdns.service` updates DNS and Docker (`unless-stopped`) starts all 5 containers. Confirm readiness at `https://docucentral-karan.duckdns.org/health/ready`.
- **Stop:** Optionally run the backup script below, run `docker compose -f docker-compose.yml -f docker-compose.staging.yml -f docker-compose.aws.yml stop`, and stop the EC2 instance in the AWS Console so compute charges stop when idle.

### Backup and Restore
- **Backup (`deploy/scripts/backup-postgres-s3.sh`):** Creates a timestamped `pg_dump --format=custom` archive inside `db` (capturing all 26 RLS tables), verifies SHA-256 and archive readability locally, uploads `.dump` + `.dump.sha256` to S3 under `backups/postgres/`, then re-downloads and re-verifies both objects.
- **Restore (`deploy/scripts/restore-postgres-s3.sh`):** Verifies the dump SHA-256 checksum first, initializes `pgvector` and the 4 roles, restores into a fresh database (or a temporary database before rename-swapping for primary replacement, gated by `--allow-replace-primary` plus explicit confirmation), and asserts that `vector`, **26** `FORCE ROW LEVEL SECURITY` tables, and the **6** `SECURITY DEFINER` functions owned by `docucentral_queue_definer` all exist. Primary swap succeeds only after `/health/ready` passes; otherwise an `EXIT`/`INT`/`TERM` trap inspects `pg_database` and rolls back automatically.

> **S3 Backup Note:** Denying `s3:DeleteObject` / `s3:DeleteObjectVersion` on `backups/*` blocks deletion, not `s3:PutObject` overwrite—backups are **not** WORM-immutable. Unique timestamped filenames prevent accidental overwrites.

<details>
<summary><strong>Key Deployment Commands</strong></summary>

```bash
# Validate Compose overlays without printing secrets (from /opt/docucentral)
COMPOSE_DISABLE_ENV_FILE=1 python3 deploy/scripts/check-staging-compose.py
COMPOSE_DISABLE_ENV_FILE=1 python3 deploy/scripts/check-aws-compose.py --check-host-routes
docker compose -f docker-compose.yml -f docker-compose.staging.yml -f docker-compose.aws.yml config --quiet

# Smoke test against running staging URL
BASE_URL="https://docucentral-karan.duckdns.org" ./deploy/scripts/staging-smoke.sh

# Storage checksum reconciliation (keyless S3 IAM)
docker compose -f docker-compose.yml -f docker-compose.staging.yml -f docker-compose.aws.yml \
  exec -T backend python -m app.storage.recovery --verify-checksums

# Backup PostgreSQL to S3
sudo bash /opt/docucentral/deploy/scripts/backup-postgres-s3.sh

# Non-destructive restore drill into a separate DB
sudo bash /opt/docucentral/deploy/scripts/restore-postgres-s3.sh \
  --key backups/postgres/<backup-filename>.dump \
  --target-db docucentral_restore_drill
```

</details>

---

## 17. Design Decisions, Known Limitations, and Future Work

### Architecture Decision Records (ADRs)
- [ADR-001: Modular Monolith](docs/adr/001-modular-monolith.md)
- [ADR-002: PostgreSQL 18 + pgvector](docs/adr/002-postgresql-pgvector.md)
- [ADR-003: Custom RAG Pipeline (No LangChain)](docs/adr/003-custom-rag-no-langchain.md)
- [ADR-004: Provider-Neutral AI & Parser/OCR Abstractions](docs/adr/004-ai-and-parser-abstraction.md)
- [ADR-005: PostgreSQL-Backed Job Queue with Fencing & Tombstones](docs/adr/005-postgres-job-queue.md)
- [ADR-006: Session Auth, Argon2id & 4-Role RLS Isolation](docs/adr/006-auth-and-tenant-isolation.md)
- [ADR-007: Upload-Intent & Storage Consistency Lifecycle](docs/adr/007-document-storage-lifecycle.md)

### Known Limitations
- **Citation label mismatch (`[C1]` vs. `[1]`):** In `backend/app/rag/service.py`, retrieved sources are labeled `[C1]`, `[C2]`, etc. inside the prompt (so streamed answers cite `[C1]`), while the clickable source links/badges in `frontend/src/app/(dashboard)/chat/page.tsx` display `[1]`, `[2]`, etc.
- **Non-retryable jobs can still be retried:** `JobWorker.process_one` skips retries only when a handler raises `NonRetryableJobError` (which moves straight to `dead`). Ordinary exceptions—such as unexpected parser failures outside `UnsupportedMediaTypeError`, or `AIProviderError` responses like 4xx auth/configuration errors—fall through to `except Exception` and call `fail_job(..., retryable=True)`, retrying with exponential backoff up to `max_attempts`.
- **Mobile PDF preview fallback:** Browsers without a built-in inline PDF viewer (`navigator.pdfViewerEnabled === false`, such as Android Chrome) show an **Open PDF** button instead of an embedded `<iframe>`.
- **Single-host staging downtime:** The AWS demo runs on one EC2 instance that is stopped when idle, so there is downtime during stops, restarts, and deployments.
- **Process-local rate limiting:** Both auth rate limiting and the AI Audit Assistant limiter (`15` requests / `60s`) live in memory per API process rather than a shared store.
- **No self-delete API for users or organizations:** Running `deploy/scripts/staging-smoke.sh` deletes its uploaded document, but leaves its synthetic smoke user and organization in the database.
- **Console email provider note:** When `EMAIL_PROVIDER=console` is used outside local development, `ConsoleEmailProvider` in `backend/app/auth/email.py` logs only a masked recipient and stores the reset URL in an in-memory outbox (exposed only on `/dev/outbox` in dev)—it does **not** print reset links to server logs. *(Note: `docs/deployment/AWS_FREE_PLAN_STAGING.md` still states logs contain reset URLs; the code does not.)*
- **Disabled integrations by default:** Outbound webhooks (`OUTBOUND_WEBHOOKS_ENABLED=false`) and external AI inside the Audit Assistant (`AUDIT_ASSISTANT_ALLOW_EXTERNAL_AI=false`) stay off unless explicitly enabled.
- **Temporary Pillow audit exception:** CI runs `pip-audit --ignore-vuln CVE-2026-137940` until Pillow `13.1.0` ships (`PIL.ImageMath` is not used).

### Future Work
- Align in-text RAG citation markers with UI source badges (e.g., render `[C1]` consistently or map both to `[1]`).
- Classify non-retryable parser errors and 4xx `AIProviderError` responses as `NonRetryableJobError` so they fail immediately instead of burning retry attempts.
- Add shared (e.g., PostgreSQL-backed) rate limiting if scaling past one API instance.
- Upgrade Pillow to `13.1.0` and remove the temporary `pip-audit` ignore flag.
- Automate AWS deploys with GitHub Actions OIDC + SSM `SendCommand` if continuous staging deployment is later desired.
- Add real screenshots and a recorded walkthrough video once captured.

---

## 18. Glossary

- **Alembic** — A Python tool that tracks and applies step-by-step database schema changes (migrations).
- **Argon2id** — A slow, memory-hard hashing algorithm used to protect stored passwords so plaintext passwords cannot be recovered.
- **C4 Model** — A way to draw software architecture at four zoom levels: Context, Container, Component, and Code.
- **CI (Continuous Integration)** — Automated checks (linting, typing, tests, builds) run by GitHub Actions on every push or pull request.
- **CSP (Content-Security-Policy)** — An HTTP header telling browsers which scripts, frames, and images a page is allowed to load.
- **CSRF (Cross-Site Request Forgery)** — An attack where another website tricks a logged-in browser into sending an unwanted request; mitigated here with `SameSite=Lax` cookies and the required `X-Requested-With` header.
- **Embedding** — A list of numbers representing the meaning of text so similar passages can be found mathematically.
- **Fencing Token** — A monotonically increasing number attached to a background job claim so a slow or crashed worker cannot overwrite newer work.
- **HNSW** — Hierarchical Navigable Small World graph, a fast approximate index for vector similarity search in `pgvector`.
- **HITL (Human-in-the-Loop)** — A workflow step where a person reviews or corrects uncertain AI output before it is treated as final.
- **IAM Instance Profile** — An AWS role attached to an EC2 server so software accesses S3 using short-lived credentials automatically, with zero static keys in `.env`.
- **IMDSv2** — EC2's Instance Metadata Service (v2), blocked from untrusted containers by firewall rules.
- **Idempotency** — Ensuring repeating the same operation (like a webhook or job) does not create duplicate side effects.
- **Migration** — A versioned script that safely updates database tables and indexes.
- **Modular Monolith** — One deployable codebase cleanly split into internal domain modules instead of separate microservices.
- **OCR (Optical Character Recognition)** — Extracting readable text from images or scanned PDF pages.
- **OOXML** — ZIP-based Microsoft Office document formats (`.docx`, `.xlsx`, `.pptx`).
- **pgvector** — A PostgreSQL extension that stores vectors and accelerates similarity search inside the database.
- **RAG (Retrieval-Augmented Generation)** — Finding relevant document chunks first and giving them to an AI model so answers stay grounded with sources.
- **RLS (Row-Level Security)** — A PostgreSQL feature that enforces per-organization row filtering automatically on every query.
- **RRF (Reciprocal Rank Fusion)** — A simple formula that blends keyword-search rankings and vector-search rankings into one combined list.
- **SSE (Server-Sent Events)** — A one-way HTTP stream used to send AI chat tokens from backend to browser as they are generated.
- **SSRF (Server-Side Request Forgery)** — An attack tricking a server into sending requests to internal/private network addresses.
- **TLS / HTTPS** — Encryption protecting traffic between browsers and the server (managed automatically by Caddy).
- **Webhook** — An automated HTTP callback sent to another system when an event occurs.
