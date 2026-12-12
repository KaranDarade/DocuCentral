# ADR-002: PostgreSQL 18 + pgvector as Unified Data & Vector Store

- **Status:** Accepted (Phase 1 Schema Implemented; Vector Columns Planned for Phase 5)
- **Context:** DocuCentral requires ACID relational storage, Row-Level Security (RLS), transactional job queueing, and future dense vector similarity search.
- **Decision:** Use PostgreSQL (`pgvector/pgvector:pg18` in Docker/CI) rather than adding a separate vector database (Qdrant, Pinecone, Weaviate).
- **Consequences:** Eliminates cross-store synchronization bugs and honors the 8 GB RAM constraint. Tenant isolation (`FORCE ROW LEVEL SECURITY`) will apply uniformly to vector embeddings in Phase 5. Note: Local Windows PostgreSQL installs without compiled `pgvector` skip `CREATE EXTENSION vector` in Phase 1; Docker/CI uses `pgvector/pgvector:pg18`.
