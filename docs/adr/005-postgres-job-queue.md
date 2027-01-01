# ADR-005: PostgreSQL-Backed Job Queue with Fencing & Tombstones

- **Status:** Accepted (Implemented & Hardened through PR #10)
- **Context:** Document parsing, extraction, and embedding require reliable asynchronous execution without adding Redis/Celery to an 8 GB dev machine.
- **Decision:** Use PostgreSQL `processing_jobs` claimed atomically via `MATERIALIZED` CTE + `FOR UPDATE SKIP LOCKED`, protected by monotonic `fencing_token`s, 120s leases, conditional heartbeats, exponential backoff with jitter, a reaper, and separate 365-day `job_idempotency_keys` tombstones.
- **Consequences:** Transactional enqueueing with domain writes, zero extra broker infrastructure, and immunity to zombie-worker overwrites.
- **Implementation Notes (at `b017f75`):** Hardened across PR #5 (`JobWorker.fail_job` restricts document-status failure updates strictly to document-pipeline job types, isolating webhook/workflow dead-letters), PR #6 (archive-vs-worker race guards, parent-first `documents -> processing_jobs` lock ordering, `StaleLeaseError` classification, isolated child handler tasks with cancellation-state classification and `worker_handler_cleanup_failed` logging), and PR #10 (cross-platform SIGTERM handling and transient DB error backoff).
