# ADR-003: Custom RAG Pipeline (No LangChain)

- **Status:** Accepted (Planned for Phase 5)
- **Context:** DocuCentral requires permission-aware retrieval, strict source citation validation, and deterministic tenant filtering.
- **Decision:** Implement a direct, custom RAG pipeline (`chunk -> embed -> pgvector HNSW filtered search -> prompt -> citation verification`) rather than adopting LangChain.
- **Consequences:** Full control over SQL/RLS filtering, `nomic-embed-text` task prefixes, citation span validation, and zero opaque framework abstractions.
