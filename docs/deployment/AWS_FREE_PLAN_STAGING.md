# DocuCentral — AWS Free Plan Single-Host Staging Runbook (`ap-southeast-2`)

> **Portfolio Demonstration Scope:** DocuCentral uses synthetic demonstration documents only — not real customer data. All services run fail-closed with `OUTBOUND_WEBHOOKS_ENABLED=false`, `WEBHOOK_ALLOW_PRIVATE_IPS=false`, `AUDIT_ASSISTANT_ALLOW_EXTERNAL_AI=false`, `AI_PROVIDER=deterministic`, `EMBEDDING_PROVIDER=deterministic`, and `EMAIL_PROVIDER=console`.
>
> **Cost & Credit Disclaimer:** Earlier planning snapshots referenced `$100` / `183` Free Plan days and `~$6.21/month` for ~30 minutes/day of runtime. Those are **historical assumptions, not verified current pricing or available credits**. Always check live `ap-southeast-2` pricing and your actual remaining credits/expiration in AWS Billing before provisioning.

---

## 1. Architecture Summary

- **Region:** Asia Pacific (Sydney) `ap-southeast-2`
- **Compute:** `m7i-flex.large` (`2 vCPU`, `8 GiB RAM`, Ubuntu Server 24.04 LTS, `40 GB` encrypted `gp3` root EBS)
- **Access:** AWS Systems Manager Session Manager only (**no SSH / port `22`**)
- **Ingress:** Security Group allows **TCP `80` and `443` only** → Caddy (`caddy:2.9-alpine`) automatic Let's Encrypt TLS over DuckDNS (`<subdomain>.duckdns.org`)
- **Storage:** Private S3 bucket (`SSE-S3`, Versioning, Block Public Access, TLS-only policy), **keyless EC2 IAM instance-profile auth** (empty `S3_ENDPOINT_URL`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`)
- **Container Caps (`6,144 MiB` = `6.0 GiB` total, `WORKER_MAX_CONCURRENT_JOBS=1`):**
  - `db`: `1536M` (`10.250.0.10`)
  - `backend`: `1536M` (`10.250.0.11`, `edge_proxy: 172.30.0.3`, `start_period: 30s`)
  - `worker`: `2048M` (`10.250.0.12`, `WORKER_MAX_CONCURRENT_JOBS=1`)
  - `frontend`: `768M` (`10.250.0.13`, `edge_proxy: 172.30.0.4`)
  - `proxy`: `256M` (`edge_proxy: 172.30.0.2`, `TRUSTED_PROXY_CIDRS=["172.30.0.2/32"]`)
  - **Important:** These memory caps are **configured cgroup limits, not evidence of runtime capacity**. Build images sequentially and verify memory/swap/OOM behavior under synthetic load during acceptance testing.

---

## 2. Manual AWS Console Prerequisites (Must Pass Before Provisioning)

Confirm in **AWS Console → `ap-southeast-2` (Sydney)** without upgrading from the Free Plan:
1. Current remaining Free Plan credits and expiration date; configure advisory AWS Budget email alerts (note: Budget alerts are **delayed notifications, not hard spending caps**).
2. `m7i-flex.large` availability in at least one `ap-southeast-2` AZ (`EC2 → Instance Types`).
3. **Service Quotas → Amazon EC2 (`ap-southeast-2`):** `Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) instances` is **`>= 2` vCPUs**.
4. CloudFormation (`CAPABILITY_IAM`), IAM role, and instance-profile creation are permitted.
5. S3 bucket creation and TLS-only `PutBucketPolicy` are permitted alongside `BlockPublicPolicy: true`.
6. AWS Systems Manager Session Manager is available in `ap-southeast-2`.

---

## 3. IAM & S3 Security Model (Honest Guarantees)

- **Role permissions (`DocuCentralStagingS3LeastPrivilege`):**
  - `AmazonSSMManagedInstanceCore` (Session Manager only).
  - `s3:ListBucket` + `s3:GetBucketLocation` on the single staging bucket ARN. **Design note:** `s3:ListBucket` is intentionally not restricted by `s3:prefix` because AWS S3 checks unrestricted `ListBucket` during `head_object`/`get_object` on missing keys to return `404` (`NoSuchKey`) instead of `403` (`AccessDenied`). DocuCentral's `_map_s3_error()` maps `403` to HTTP `503 storage_unavailable` rather than `404 not_found`.
  - `s3:GetObject`, `s3:PutObject`, `s3:AbortMultipartUpload` on `arn:aws:s3:::<bucket>/*`.
  - `s3:DeleteObject` restricted **strictly** to `arn:aws:s3:::<bucket>/orgs/*`.
  - **Explicitly omitted:** `s3:DeleteObject` on `backups/*` and `s3:DeleteObjectVersion` anywhere.
- **Backups are NOT WORM-immutable:** Denying delete permissions stops deletion, **not** `s3:PutObject` overwrite (which creates a new version). Unique UTC timestamps (`docucentral_YYYYMMDDTHHMMSSZ.dump`) prevent *accidental* overwrites only; prior versions remain recoverable only until noncurrent lifecycle expiration.
- **Versioned-bucket lifecycle timing:**
  - `backups/` current expiration (`7` days) inserts a **delete marker** (logical expiration, not physical deletion).
  - `backups/` noncurrent expiration (`7` days) removes prior versions ~7 days *after* becoming noncurrent (so a Day 0 backup can remain physically stored ~`14+` days until S3's async sweep runs).
  - `ExpiredObjectDeleteMarker: true` runs in a separate rule to clean orphaned delete markers.
  - `orgs/` retains current document objects indefinitely; noncurrent versions expire after `30` days; incomplete multipart uploads abort after `7` days.

---

## 4. Provisioning & Deployment Sequence

1. **Create CloudFormation stack (`ap-southeast-2`):**
   - Upload `deploy/aws/cloudformation-staging.yaml`, pass `VpcId`, `SubnetId`, `BucketNamePrefix`, `InstanceType=m7i-flex.large`, `VolumeSizeGb=40`.
   - Acknowledge **`CAPABILITY_IAM`** and submit. Note `InstanceId` and `BucketName` from Outputs.
2. **Connect via SSM Session Manager (no SSH):**
   ```bash
   aws ssm start-session --region ap-southeast-2 --target <instance-id>
   ```
3. **Bootstrap Ubuntu 24.04 host:**
   ```bash
   sudo git clone --branch feat/aws-staging-deploy https://github.com/KaranDarade/DocuCentral.git /opt/docucentral
   cd /opt/docucentral
   sudo bash deploy/scripts/aws-ec2-bootstrap.sh
   ```
   *(Switch to `main` after `feat/aws-staging-deploy` is merged.)*
   (Verifies non-overlapping CIDRs via IMDSv2 + `ip -4 route show`, installs Docker + Compose `>= 2.24.4` + AWS CLI v2, creates `2 GB` swapfile, installs persistent `DOCUCENTRAL-IMDS` IPv4/IPv6 firewall rules with `PartOf=docker.service`, and installs DuckDNS boot sync.)
4. **Configure DuckDNS (free dynamic DNS):**
   - Edit `/etc/docucentral/duckdns.env` (`chmod 600`) with your subdomain and token (never commit or share).
   - Run `sudo systemctl start docucentral-duckdns.service` and confirm `OK` in `journalctl -u docucentral-duckdns.service`.
5. **Create `/opt/docucentral/.env` (`chmod 600`):**
   - Generate `SECRET_KEY` (`openssl rand -hex 32`) and unique strong passwords for `POSTGRES_PASSWORD`, `APP_DB_PASSWORD`, `WORKER_DB_PASSWORD`, `MIGRATOR_DB_PASSWORD`.
   - Set:
     ```dotenv
     STAGING_DOMAIN=<subdomain>.duckdns.org
     FRONTEND_URL=https://<subdomain>.duckdns.org
     CORS_ORIGINS=["https://<subdomain>.duckdns.org"]
     STORAGE_BACKEND=s3
     S3_REGION=ap-southeast-2
     S3_BUCKET=<BucketName-from-CloudFormation-Output>
     S3_ENDPOINT_URL=
     S3_ACCESS_KEY_ID=
     S3_SECRET_ACCESS_KEY=
     AI_PROVIDER=deterministic
     EMBEDDING_PROVIDER=deterministic
     EMAIL_PROVIDER=console
     OUTBOUND_WEBHOOKS_ENABLED=false
     ```
   - Never store AWS access keys or secret keys in `.env`.
6. **Validate rendered Compose configs:**
   ```bash
   COMPOSE_DISABLE_ENV_FILE=1 python3 deploy/scripts/check-staging-compose.py
   COMPOSE_DISABLE_ENV_FILE=1 python3 deploy/scripts/check-aws-compose.py --check-host-routes
   docker compose -f docker-compose.yml -f docker-compose.staging.yml -f docker-compose.aws.yml config --quiet
   ```
   *(Note: Pass `COMPOSE_DISABLE_ENV_FILE=1` to both check scripts because an existing `/opt/docucentral/.env` causes a false failure. `check-aws-compose.py` validates synthetic test values, not `/opt/docucentral/.env`; `docker compose ... config --quiet` validates the real `/opt/docucentral/.env` configuration without printing secrets.)*
7. **Sequential image build (prevents OOM during `pnpm build` + Python installs):**
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.staging.yml -f docker-compose.aws.yml build backend
   docker compose -f docker-compose.yml -f docker-compose.staging.yml -f docker-compose.aws.yml build worker
   docker compose -f docker-compose.yml -f docker-compose.staging.yml -f docker-compose.aws.yml build frontend
   ```
8. **Start database first, then application services:**
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.staging.yml -f docker-compose.aws.yml up -d db
   docker compose -f docker-compose.yml -f docker-compose.staging.yml -f docker-compose.aws.yml up -d backend worker frontend proxy
   ```

---

## 5. Acceptance Checks (Including Memory, Swap, OOM & IMDSv2)

1. **Smoke test (API + worker + `/login` security headers + inline preview `SAMEORIGIN`):**
   ```bash
   BASE_URL="https://<subdomain>.duckdns.org" ./deploy/scripts/staging-smoke.sh
   ```
   *(Cleans up the uploaded smoke document via trap without masking original failures. Because the API has no self-delete endpoint for users or organizations, synthetic smoke user/organization records remain as logged residual data.)*
2. **Memory, swap & OOM-pressure check (under synthetic document upload + OCR):**
   ```bash
   free -h
   docker stats --no-stream
   dmesg -T | grep -iE 'oom|killed process' || echo "No OOM events"
   cat /proc/pressure/memory 2>/dev/null || true
   ```
3. **IMDSv2 isolation & dual-network check:**
   - Verify `db`, `frontend`, and `proxy` **cannot** reach `http://169.254.169.254/latest/api/token` (times out / dropped).
   - Verify `ip route get 169.254.169.254` from `backend` uses either `10.250.0.11` or `172.30.0.3` (both allowed in `DOCUCENTRAL-IMDS` with no `ESTABLISHED,RELATED` bypass rule ahead of IMDS checks).
   - Verify IPv6 `fd00:ec2::254` is blocked by `DOCUCENTRAL-IMDS6` (or Docker IPv6 container networking is confirmed disabled if `ip6tables` `DOCKER-USER` is absent).
   - Restart Docker (`sudo systemctl restart docker`) and confirm `iptables -L DOCKER-USER -n -v` still shows `DOCUCENTRAL-IMDS` at position 1!
4. **S3 keyless IAM & storage recovery check:**
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.staging.yml -f docker-compose.aws.yml \
     exec -T backend python -m app.storage.recovery --verify-checksums
   ```

---

## 6. Daily Start / Stop Procedure (Stop-When-Idle)

- **Start before demo:** Start the EC2 instance in `ap-southeast-2` Console → `docucentral-duckdns.service` updates public IPv4 on boot → Docker `unless-stopped` starts all 5 containers → wait ~60s and check `https://<subdomain>.duckdns.org/health/ready`.
- **Stop after demo:** Optionally run `deploy/scripts/backup-postgres-s3.sh` → `docker compose ... stop` → Stop the EC2 instance in Console (pauses hourly compute + IPv4 charges; EBS persists).

---

## 7. Backup & Restore

- **Backup (`backup-postgres-s3.sh`):**
  ```bash
  sudo bash /opt/docucentral/deploy/scripts/backup-postgres-s3.sh
  ```
  - Parses only allowlisted literal keys from `.env` via Python (never `source .env`).
  - Uses collision-resistant filenames (`docucentral_<UTC>_<PID>_<nonce>.dump`, native `-Fc` format — **not** double-gzipped) and refuses to overwrite if either S3 key already exists (`head-object`).
  - Runs `pg_dump --format=custom` inside `db` as container `POSTGRES_USER` (`SUPERUSER`/`BYPASSRLS`, capturing all `26` `FORCE ROW LEVEL SECURITY` tables with zero passwords in host argv/logs).
  - Verifies archive TOC readability and SHA-256 locally, uploads `.dump` and `.dump.sha256`, then **re-downloads both objects from S3** to verify end-to-end readability, checksum match, and TOC before reporting success.
  - **Reminder:** S3 Versioning is **not** WORM or immutable backup protection. Denying `s3:DeleteObject` / `s3:DeleteObjectVersion` on `backups/*` blocks deletion, not `s3:PutObject` overwrite.
- **Safe restore drill (`restore-postgres-s3.sh` — non-destructive fresh DB):**
  ```bash
  sudo bash /opt/docucentral/deploy/scripts/restore-postgres-s3.sh \
    --key backups/postgres/docucentral_<UTC>_<PID>_<nonce>.dump \
    --target-db docucentral_restore_drill
  ```
  - **Primary database protection:** `--allow-replace-primary` alone **never** authorizes replacing the primary database; a second explicit confirmation is required (either interactive exact database-name entry on a TTY, or `--yes`). Non-interactive runs without `--yes` abort immediately.
  - **Safe rename-swap & rollback:** Primary replacement restores and asserts into a temp DB (`<primary>_rtmp_<nonce>`) while `backend`/`worker` keep running, then stops `backend`/`worker`, renames `<primary>` → `<primary>_prev_<nonce>` and `<temp>` → `<primary>`, restarts `backend`/`worker`, and marks the swap successful **only after** `GET /health/ready` passes. The rollback trap handles `EXIT`/`INT`/`TERM` by inspecting `pg_database` directly (not only shell flags). The old `<primary>_prev_<nonce>` DB is retained until you manually drop it.
  - **Storage checksum failure after healthy swap:** If `--verify-storage-checksums` fails *after* `/health/ready` passes, the script does **not** roll back automatically; it exits nonzero and prints exact manual rollback commands.
  - **Manual recovery after reboot or SIGKILL mid-swap:** Check `SELECT datname FROM pg_database ORDER BY datname;` as `postgres` in `db`:
    1. **Only `<primary>_rtmp_<nonce>` exists alongside `<primary>`:** Swap never started; terminate connections and `DROP DATABASE :"tmp";` (primary untouched).
    2. **`<primary>_prev_<nonce>` exists and `<primary>` is missing:** Swap stopped after rename #1; stop `backend`/`worker`, run `ALTER DATABASE :"prev" RENAME TO :"primary";`, drop any `<primary>_rtmp_<nonce>`, and start `backend`/`worker`.
    3. **Both `<primary>_prev_<nonce>` and `<primary>` exist:** Rename completed before reboot/kill; verify `/health/ready`. If healthy, keep `<primary>` (drop `_prev_` only after confirmation); if unhealthy, stop `backend`/`worker`, rename `<primary>` → `<primary>_fail_<nonce>`, rename `<primary>_prev_<nonce>` → `<primary>`, and start `backend`/`worker`.
  - Validates PostgreSQL identifiers (syntax + `<= 63` UTF-8 bytes, including derived temp/prev/fail names) and rejects path traversal in `--key`.
  - Verifies the **database dump SHA-256 checksum** (and sidecar filename) **before** touching PostgreSQL — kept completely separate from **application S3 object-storage integrity verification** (`--verify-storage-checksums`, which invokes `app.storage.recovery --verify-checksums`).
  - Initializes `vector` and the 4 roles via `01-init-roles.sh`, restores as `postgres` preserving ownership/ACL/RLS, and **asserts** (exiting nonzero on any failure):
    1. `vector` extension exists.
    2. Exactly **`26`** `FORCE ROW LEVEL SECURITY` tables exist in `public`.
    3. Exactly the **`6`** expected `SECURITY DEFINER` control-plane functions exist and are all owned by `docucentral_queue_definer`.
  - Cleanup removes only local temporary directories — never Docker/database volumes.

## 8. Remaining Operational Limitations & Cost Controls

- **Cost controls:** Stop EC2 immediately after each demo session (a single forgotten weekend burns far more than an entire month of 30-min/day demos). Periodically prune unused build cache (`docker builder prune -f && docker image prune -f`; **never** `docker volume prune`). Do not allocate Elastic IPs, extra volumes, or unmonitored snapshots.
- **Operational limitations:** Single-host staging has downtime during deploys/reboots and when EC2 is stopped; `EMAIL_PROVIDER=console` logs reset URLs to `docker compose ... logs backend` instead of sending email; AI/embeddings run in `deterministic` mode; outbound webhooks stay disabled (`OUTBOUND_WEBHOOKS_ENABLED=false`); the AI Audit Assistant rate limiter is process-local in-memory.
- **Caddy TLS certificate issues:** Confirm DuckDNS resolves to current public IPv4 (`dig +short <subdomain>.duckdns.org`), ports `80`/`443` are open in the Security Group, and inspect `docker compose ... logs proxy`.
- **Future CI/CD (documentation-only):** When automated deploys are later desired, use GitHub Actions OIDC (`token.actions.githubusercontent.com`) scoped to branch `main` invoking `ssm:SendCommand` on the tagged EC2 instance — no workflow file is created in this iteration.
