# ADR-001: Modular Monolith Architecture

- **Status:** Accepted (Implemented)
- **Context:** A solo-developed B2B IDP platform needs clean domain boundaries without distributed-systems overhead (network serialization, service discovery, distributed tracing) or high idle RAM usage on an 8 GB development machine.
- **Decision:** Build FastAPI as a modular monolith (`core`, `auth`, `organizations`, `audit`, `processing`, plus future `documents`, `extraction`, `review`, `knowledge`, `workflows`) with a separate standalone `worker` process sharing the codebase.
- **Consequences:** Modules communicate through explicit service interfaces and repositories; cross-module imports bypasses are avoided. Splitting out a service later remains straightforward if scaling requires it.
- **Implementation Notes (at `b017f75`):** All planned domain modules are implemented under `backend/app/` (`ai`, `audit`, `auth`, `core`, `documents`, `eval`, `extraction`, `notifications`, `organizations`, `parsing`, `processing`, `rag`, `reviews`, `storage`, `workflows` — 15 packages) alongside the standalone `app.processing.worker` process.
