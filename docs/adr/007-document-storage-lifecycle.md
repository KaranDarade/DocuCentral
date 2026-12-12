# ADR-007: Upload-Intent & Storage Consistency Lifecycle

- **Status:** Accepted (Phase 1 `upload_intents` Schema Implemented; Upload/Storage Pipeline Planned for Phase 2, D4 Approved)
- **Context:** Local/S3 object storage and PostgreSQL cannot share an ACID transaction; naive compensation on ambiguous DB commit errors risks deleting committed files.
- **Decision:** Create a durable `upload_intents` row before streaming to `.staging/<intent_id>`, validate magic bytes / ZIP-bomb / page limits (D4: 50 MB / 200 pages), promote outside the DB transaction (`os.replace` / S3 `PutObject`), and finalize TX2 with `SELECT ... FOR UPDATE` on `upload_intents` held until `documents` + `processing_jobs` + `committed` commit. Ambiguous commit errors never delete storage directly; the cross-tenant reconciler (`claim_expired_upload_intents` / `reap_stuck_upload_intents`) resolves expired intents safely.
- **Consequences:** Eliminates the finalization-vs-reconciliation race and prevents dangling DB references.
