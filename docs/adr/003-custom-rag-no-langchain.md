# ADR-003: Custom RAG Pipeline (No LangChain)

- **Status:** Accepted (Implemented; Live Cloud Embedding Credentials Pending)
- **Context:** DocuCentral requires permission-aware retrieval, strict source citation validation, and deterministic tenant filtering.
- **Decision:** Implement a direct, custom RAG pipeline (`chunk -> embed -> pgvector HNSW filtered search -> prompt -> citation verification`) rather than adopting LangChain.
- **Consequences:** Full control over SQL/RLS filtering, `nomic-embed-text` task prefixes, citation span validation, and zero opaque framework abstractions.
- **Implementation Notes (at `b017f75`):** Implemented under `backend/app/rag/` with savepointed `hnsw.iterative_scan = 'relaxed_order'` (with `hnsw.ef_search` fallback), embedding-space stamping (`metadata_json`) and `app.rag.reindex` cutover CLI, creator-private conversation scoping, three-transaction DB-pool-safe SSE streaming, and PR #7 hardening (version isolation, transactional empty re-index cleanup, Option A zero-hit abstention with `generation_skipped: true`, and case-insensitive citation marker validation). Live local Ollama inference was historically verified (`2026-12-03`); live Gemini/OpenAI embedding and generation verification remains pending external credentials.
