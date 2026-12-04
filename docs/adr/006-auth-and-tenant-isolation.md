# ADR-006: Session Auth, Argon2id & 4-Role PostgreSQL RLS Isolation

- **Status:** Accepted (Phase 1 Implemented; D2, D3, D5 Approved)
- **Context:** Multi-tenant B2B SaaS requires defense-in-depth against cross-tenant leaks and credential theft.
- **Decision:**
  - Hash passwords with Argon2id (`argon2-cffi`; `passlib` rejected on Python 3.12).
  - Issue 256-bit `HttpOnly; SameSite=Lax` session cookies stored as SHA-256 hashes with 7-day absolute / 24-hour idle expiry (D2), SPA `X-Requested-With` CSRF protection, and single-use password reset tokens (`ConsoleEmailProvider` in dev, D5).
  - Validate per-request `X-Organization-Id` against DB membership (D3) and set `set_config('app.current_org_id', ..., true)` (`SET LOCAL`) inside transactions.
  - Enforce 4 PostgreSQL roles (`docucentral_migrator`, `docucentral_app`, `docucentral_worker`, and `NOLOGIN NOINHERIT BYPASSRLS` `docucentral_queue_definer` owning only the 4 queue/reconciler functions with minimum column grants).
- **Consequences:** Eliminates connection-pool RLS poisoning and prevents runtime roles from escalating privileges or accessing cross-tenant data.
