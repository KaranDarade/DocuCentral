# ADR-005: PostgreSQL-Backed Job Queue with Fencing & Tombstones

- **Status:** Accepted (Phase 1 Implemented)
- **Context:** Document parsing, extraction, and embedding require reliable asynchronous execution without adding Redis/Celery to an 8 GB dev machine.
- **Decision:** Use PostgreSQL `processing_jobs` claimed atomically via `MATERIALIZED` CTE + `FOR UPDATE SKIP LOCKED`, protected by monotonic `fencing_token`s, 120s leases, conditional heartbeats, exponential backoff with jitter, a reaper, and separate 365-day `job_idempotency_keys` tombstones.
- **Consequences:** Transactional enqueueing with domain writes, zero extra broker infrastructure, and immunity to zombie-worker overwrites.
