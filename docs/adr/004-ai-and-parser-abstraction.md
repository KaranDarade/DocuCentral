# ADR-004: Provider-Neutral AI & Parser/OCR Abstractions

- **Status:** Accepted (D1 & D6 Approved; Implementation in Phases 2–3)
- **Context:** Local development uses Ollama (`qwen3:4b`, `nomic-embed-text`) on 8 GB RAM, while production requires cloud API flexibility. Similarly, PDF/OCR parsing must balance MIT/Apache licensing (D1) against RAM and table accuracy.
- **Decision:** Define `AIProvider`, `DocumentParser`, and `OCRProvider` protocols. Restrict production dependencies to MIT/Apache-2.0 packages and model weights unless an explicit commercial license is approved (D1). Select the cloud AI vendor in Phase 3 (D6).
- **Consequences:** Local dev and cloud production share identical business logic; no vendor lock-in or AGPL surprises.
