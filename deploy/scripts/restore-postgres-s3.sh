#!/usr/bin/env bash
set -euo pipefail

# Non-destructive PostgreSQL restore helper from private S3 backup (IAM role auth).
# Safeguards:
# - Parses only allowlisted literal keys from .env via Python (NO `source .env`).
# - Refuses to overwrite the primary database unless BOTH --allow-replace-primary AND
#   a second explicit confirmation (--yes OR interactive exact DB-name match) are provided.
# - Validates PostgreSQL database identifiers (syntax + <= 63 UTF-8 bytes).
# - Verifies SHA-256 dump checksum BEFORE touching PostgreSQL.
# - Restores as db container's POSTGRES_USER (SUPERUSER) preserving pgvector, the 4 roles,
#   all 26 FORCE ROW LEVEL SECURITY tables, and ownership of all 6 SECURITY DEFINER
#   control-plane functions under docucentral_queue_definer.
# - Asserts vector extension, 26 FORCE RLS tables, and all 6 SECURITY DEFINER function
#   names/owners; exits nonzero if any assertion fails.
# - Never deletes database volumes during cleanup.
# - Keeps DB dump checksum verification separate from S3 object-storage integrity
#   verification (--verify-storage-checksums).
#
# Usage (safe drill into a fresh DB):
#   ./deploy/scripts/restore-postgres-s3.sh \
#     --key backups/postgres/docucentral_20261225T120000Z_123_abcd1234.dump \
#     --target-db docucentral_restore_drill
#
# Usage (replacing primary DB — requires --allow-replace-primary plus --yes or TTY confirmation):
#   ./deploy/scripts/restore-postgres-s3.sh \
#     --key backups/postgres/docucentral_20261225T120000Z_123_abcd1234.dump \
#     --target-db docucentral \
#     --allow-replace-primary \
#     --yes \
#     --verify-storage-checksums

S3_KEY=""
TARGET_DB=""
ALLOW_REPLACE_PRIMARY="false"
ASSUME_YES="false"
RUN_VERIFY_STORAGE_CHECKSUMS="false"

while [ $# -gt 0 ]; do
  case "$1" in
    --key)
      [ $# -ge 2 ] || { echo "ERROR: --key requires a value." >&2; exit 1; }
      S3_KEY="$2"
      shift 2
      ;;
    --target-db)
      [ $# -ge 2 ] || { echo "ERROR: --target-db requires a value." >&2; exit 1; }
      TARGET_DB="$2"
      shift 2
      ;;
    --allow-replace-primary)
      ALLOW_REPLACE_PRIMARY="true"
      shift
      ;;
    --yes)
      ASSUME_YES="true"
      shift
      ;;
    --verify-storage-checksums)
      RUN_VERIFY_STORAGE_CHECKSUMS="true"
      shift
      ;;
    *)
      echo "ERROR: Unknown argument: $1" >&2
      exit 1
      ;;
  esac
done

if [ -z "$S3_KEY" ] || [ -z "$TARGET_DB" ]; then
  echo "ERROR: --key and --target-db are required." >&2
  exit 1
fi
if [[ ! "$TARGET_DB" =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ ]]; then
  echo "ERROR: Invalid --target-db identifier syntax: $TARGET_DB" >&2
  exit 1
fi
DB_BYTES="$(python3 -c 'import sys; print(len(sys.argv[1].encode("utf-8")))' "$TARGET_DB")"
if [ "$DB_BYTES" -lt 1 ] || [ "$DB_BYTES" -gt 63 ]; then
  echo "ERROR: --target-db exceeds PostgreSQL 63-byte identifier limit (${DB_BYTES} bytes)." >&2
  exit 1
fi
if [[ "$S3_KEY" != backups/postgres/*.dump ]] || [[ "$S3_KEY" == *".."* ]] || [[ "$S3_KEY" =~ [[:space:]] ]]; then
  echo "ERROR: --key must be a safe backups/postgres/*.dump key (got: $S3_KEY)" >&2
  exit 1
fi

REPO_DIR="${REPO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
ENV_FILE="${ENV_FILE:-${REPO_DIR}/.env}"
COMPOSE_ARGS=(-f "${REPO_DIR}/docker-compose.yml" -f "${REPO_DIR}/docker-compose.staging.yml" -f "${REPO_DIR}/docker-compose.aws.yml")

if [ ! -f "$ENV_FILE" ]; then
  echo "ERROR: Environment file not found: $ENV_FILE" >&2
  exit 1
fi

read -r S3_BUCKET S3_REGION PRIMARY_DB < <(python3 - "$ENV_FILE" <<'PYEOF'
import sys

allow = {"S3_BUCKET", "S3_REGION", "POSTGRES_DB"}
vals = {}
with open(sys.argv[1], "r", encoding="utf-8") as fh:
    for line in fh:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        k = k.strip()
        if k not in allow:
            continue
        v = v.strip()
        if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
            v = v[1:-1]
        vals[k] = v

bucket = vals.get("S3_BUCKET", "").strip()
region = vals.get("S3_REGION", "ap-southeast-2").strip() or "ap-southeast-2"
primary_db = vals.get("POSTGRES_DB", "docucentral").strip() or "docucentral"
if not bucket:
    raise SystemExit("ERROR: S3_BUCKET is missing or empty in .env")
if any(ch.isspace() for ch in (bucket + region + primary_db)):
    raise SystemExit("ERROR: Unexpected whitespace in S3_BUCKET, S3_REGION, or POSTGRES_DB")
print(bucket, region, primary_db)
PYEOF
)

# Primary database replacement confirmation gate (fail closed BEFORE downloading or touching DB)
if [ "$TARGET_DB" = "$PRIMARY_DB" ]; then
  if [ "$ALLOW_REPLACE_PRIMARY" != "true" ]; then
    echo "ERROR: Refusing to overwrite primary database '${PRIMARY_DB}' without --allow-replace-primary." >&2
    exit 1
  fi
  if [ "$ASSUME_YES" != "true" ]; then
    if [ ! -t 0 ]; then
      echo "ERROR: Refusing to replace primary database '${PRIMARY_DB}' non-interactively without --yes." >&2
      exit 1
    fi
    printf "WARNING: This will DROP and REPLACE primary database '%s'.\n" "$PRIMARY_DB" >&2
    read -r -p "Type the exact database name '${PRIMARY_DB}' to confirm: " CONFIRM_DB
    if [ "$CONFIRM_DB" != "$PRIMARY_DB" ]; then
      echo "ERROR: Confirmation did not match '${PRIMARY_DB}'. Aborting without changes." >&2
      exit 1
    fi
  fi
fi

# Temp dir cleanup only — never removes Docker/database volumes.
TMP_DIR="$(mktemp -d)"
chmod 700 "$TMP_DIR"
trap 'rm -rf "$TMP_DIR"' EXIT

DUMP_NAME="$(basename "$S3_KEY")"
DUMP_PATH="${TMP_DIR}/${DUMP_NAME}"
SHA_PATH="${DUMP_PATH}.sha256"

echo "[1/5] Downloading backup and checksum sidecar from s3://${S3_BUCKET}/${S3_KEY}..."
aws s3 cp "s3://${S3_BUCKET}/${S3_KEY}" "$DUMP_PATH" \
  --region "$S3_REGION" --only-show-errors
aws s3 cp "s3://${S3_BUCKET}/${S3_KEY}.sha256" "$SHA_PATH" \
  --region "$S3_REGION" --only-show-errors

echo "[2/5] Verifying SHA-256 database dump checksum BEFORE touching PostgreSQL..."
# Ensure sidecar references exactly the expected basename (prevents path-trick checksum files)
SHA_FILE_NAME="$(awk '{print $2}' "$SHA_PATH" | sed 's/^\*//')"
if [ "$SHA_FILE_NAME" != "$DUMP_NAME" ]; then
  echo "ERROR: Checksum sidecar filename mismatch (expected '${DUMP_NAME}', got '${SHA_FILE_NAME}')." >&2
  exit 1
fi
(cd "$TMP_DIR" && sha256sum -c "${DUMP_NAME}.sha256")

echo "[3/5] Preparing target database '${TARGET_DB}'..."
# SQL statements use psql variables (:'target_db' literal / :"target_db" quoted identifier)
# via stdin to avoid fragile nested shell quoting and prevent SQL injection.
if [ "$TARGET_DB" = "$PRIMARY_DB" ]; then
  echo "  (confirmed replacement of primary database '${TARGET_DB}')"
  docker compose "${COMPOSE_ARGS[@]}" exec -T db \
    sh -c 'psql -v ON_ERROR_STOP=1 -v target_db="$1" -U "$POSTGRES_USER" -d postgres' \
    -- "$TARGET_DB" >/dev/null <<'EOSQL'
SELECT pg_terminate_backend(pid)
FROM pg_stat_activity
WHERE datname = :'target_db' AND pid <> pg_backend_pid();
EOSQL
  docker compose "${COMPOSE_ARGS[@]}" exec -T db \
    sh -c 'psql -v ON_ERROR_STOP=1 -v target_db="$1" -U "$POSTGRES_USER" -d postgres' \
    -- "$TARGET_DB" <<'EOSQL'
DROP DATABASE IF EXISTS :"target_db";
CREATE DATABASE :"target_db";
EOSQL
else
  EXISTS="$(docker compose "${COMPOSE_ARGS[@]}" exec -T db \
    sh -c 'psql -tA -v ON_ERROR_STOP=1 -v target_db="$1" -U "$POSTGRES_USER" -d postgres' \
    -- "$TARGET_DB" <<'EOSQL' | tr -d '\r[:space:]'
SELECT 1 FROM pg_database WHERE datname = :'target_db';
EOSQL
)"
  if [ "$EXISTS" = "1" ]; then
    echo "ERROR: Drill target database '${TARGET_DB}' already exists; choose a fresh empty name." >&2
    exit 1
  fi
  docker compose "${COMPOSE_ARGS[@]}" exec -T db \
    sh -c 'psql -v ON_ERROR_STOP=1 -v target_db="$1" -U "$POSTGRES_USER" -d postgres' \
    -- "$TARGET_DB" <<'EOSQL'
CREATE DATABASE :"target_db";
EOSQL
fi

# Provision vector extension and the 4 least-privilege roles on the freshly created empty DB.
# Verified idempotent in docker/init-roles.sh (CREATE EXTENSION IF NOT EXISTS, IF NOT EXISTS roles).
docker compose "${COMPOSE_ARGS[@]}" exec -T db \
  sh -c 'POSTGRES_DB="$1" bash /docker-entrypoint-initdb.d/01-init-roles.sh' \
  -- "$TARGET_DB"

echo "[4/5] Restoring dump as container superuser (preserving roles, RLS, and SECURITY DEFINER owners)..."
docker compose "${COMPOSE_ARGS[@]}" exec -T db \
  sh -c 'pg_restore -U "$POSTGRES_USER" -d "$1" --exit-on-error --single-transaction' \
  -- "$TARGET_DB" < "$DUMP_PATH"

echo "[5/5] Asserting restored extension, 26 FORCE RLS tables, and 6 SECURITY DEFINER owners..."
HAS_VECTOR="$(docker compose "${COMPOSE_ARGS[@]}" exec -T db \
  sh -c 'psql -tA -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$1" -c "SELECT count(*) FROM pg_extension WHERE extname = '\''vector'\'';"' \
  -- "$TARGET_DB" | tr -d '\r[:space:]')"
if [ "$HAS_VECTOR" != "1" ]; then
  echo "FAIL: Expected pgvector extension 'vector' to exist (found count=${HAS_VECTOR})." >&2
  exit 1
fi

FORCE_RLS_COUNT="$(docker compose "${COMPOSE_ARGS[@]}" exec -T db \
  sh -c 'psql -tA -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$1" -c "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = '\''public'\'' AND c.relkind = '\''r'\'' AND c.relforcerowsecurity;"' \
  -- "$TARGET_DB" | tr -d '\r[:space:]')"
if [ "$FORCE_RLS_COUNT" != "26" ]; then
  echo "FAIL: Expected 26 FORCE ROW LEVEL SECURITY tables in public, found ${FORCE_RLS_COUNT}." >&2
  exit 1
fi

SECDEF_ROWS="$(docker compose "${COMPOSE_ARGS[@]}" exec -T db \
  sh -c 'psql -tA -F "," -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$1" -c "SELECT p.proname, pg_get_userbyid(p.proowner) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = '\''public'\'' AND p.prosecdef ORDER BY p.proname;"' \
  -- "$TARGET_DB" | tr -d '\r')"

python3 - "$SECDEF_ROWS" <<'PYEOF'
import sys

expected = {
    "claim_expired_upload_intents",
    "claim_next_jobs",
    "cleanup_expired_auth_and_queue_data",
    "reap_expired_jobs",
    "reap_stuck_upload_intents",
    "resolve_organization_invite",
}
rows = [line.strip() for line in sys.argv[1].splitlines() if line.strip()]
seen = {}
for row in rows:
    name, owner = row.split(",", 1)
    if name in seen:
        raise SystemExit(f"FAIL: Duplicate SECURITY DEFINER function detected: {name}")
    seen[name] = owner

if set(seen.keys()) != expected:
    raise SystemExit(
        f"FAIL: SECURITY DEFINER function mismatch. Expected {sorted(expected)}, found {sorted(seen.keys())}"
    )
bad_owners = {k: v for k, v in seen.items() if v != "docucentral_queue_definer"}
if bad_owners:
    raise SystemExit(
        f"FAIL: SECURITY DEFINER functions not owned by docucentral_queue_definer: {bad_owners}"
    )
print(f"Assertions passed: vector=1, force_rls_tables=26, secdef_functions={len(seen)} (all owned by docucentral_queue_definer).")
PYEOF

if [ "$RUN_VERIFY_STORAGE_CHECKSUMS" = "true" ]; then
  echo "Running separate DB-to-S3 application object-storage checksum verification..."
  docker compose "${COMPOSE_ARGS[@]}" exec -T backend \
    uv run python -m app.storage.recovery --verify-checksums
fi

echo "Restore and assertions PASSED cleanly for database '${TARGET_DB}'."
