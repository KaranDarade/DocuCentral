# ADR-006: Session Auth, Argon2id & 4-Role PostgreSQL RLS Isolation

- **Status:** Accepted (Implemented & Hardened through PR #10; Live External SMTP Pending)
- **Context:** Multi-tenant B2B SaaS requires defense-in-depth against cross-tenant leaks and credential theft.
- **Decision:**
  - Hash passwords with Argon2id (`argon2-cffi`; `passlib` rejected on Python 3.12).
  - Issue 256-bit `HttpOnly; SameSite=Lax` session cookies stored as SHA-256 hashes with 7-day absolute / 24-hour idle expiry (D2), SPA `X-Requested-With` CSRF protection, and single-use password reset tokens (`ConsoleEmailProvider` in dev, D5).
  - Validate per-request `X-Organization-Id` against DB membership (D3) and set `set_config('app.current_org_id', ..., true)` (`SET LOCAL`) inside transactions.
  - Enforce 4 PostgreSQL roles (`docucentral_migrator`, `docucentral_app`, `docucentral_worker`, and `NOLOGIN NOINHERIT BYPASSRLS` `docucentral_queue_definer` owning the control-plane `SECURITY DEFINER` functions with minimum column grants).
- **Consequences:** Eliminates connection-pool RLS poisoning and prevents runtime roles from escalating privileges or accessing cross-tenant data.
- **Implementation Notes (at `b017f75`):** Across migrations `0001`–`0007`, `FORCE ROW LEVEL SECURITY` covers **26** tenant-scoped tables (4 in `0001`, 1 in `0002`, 3 in `0003`, 6 in `0004`, 11 in `0005`, 1 in `0007`), and `docucentral_queue_definer` owns **6** `SECURITY DEFINER` control-plane functions (`claim_next_jobs`, `reap_expired_jobs`, `claim_expired_upload_intents`, `reap_stuck_upload_intents`, `cleanup_expired_auth_and_queue_data`, `resolve_organization_invite`; `claim_next_jobs` and `resolve_organization_invite` updated in `0007` for org-lifecycle safety). Additional hardening includes `audit_events` immutability triggers (`0007`), password reset with SMTP and anti-enumeration (`PR #4`), auth/org lock-ordering fixes and SMTP TLS verification (`PR #9`), and Option 1 tab-session `BroadcastChannel` handling with multi-tab logout consistency (`PR #10`). Live external SMTP relay delivery remains pending credentials.
