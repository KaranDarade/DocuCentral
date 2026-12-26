#!/usr/bin/env bash
set -euo pipefail

# Non-destructive PostgreSQL restore helper from private S3 backup (IAM role auth).
# Safeguards:
# - Parses only allowlisted literal keys from .env via Python (NO `source .env`).
# - Refuses to overwrite the primary database unless BOTH --allow-replace-primary AND
#   a second explicit confirmation (--yes OR interactive exact DB-name match) are provided.
# - Validates PostgreSQL database identifiers (syntax + <= 63 UTF-8 bytes) including derived
#   temporary and previous database names.
# - Verifies SHA-256 dump checksum BEFORE touching PostgreSQL.
# - For primary replacement: restores into a temp database, runs 01-init-roles.sh and ALL
#   assertions against it while backend/worker keep serving, then stops backend/worker and
#   swaps by renaming. Treats the swap as successful ONLY after backend /health/ready passes.
# - Rollback trap (EXIT, INT, TERM) decides actions by inspecting pg_database directly
#   (not only shell flags). Retains the old database until the operator manually drops it.
# - If --verify-storage-checksums fails AFTER a healthy swap, does NOT auto-roll back;
#   exits nonzero and prints exact manual rollback commands.
# - Never deletes Docker/database volumes during cleanup.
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

validate_pg_ident() {
  local name="$1"
  local label="$2"
  if [[ ! "$name" =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ ]]; then
    echo "ERROR: Invalid ${label} identifier syntax: ${name}" >&2
    exit 1
  fi
  local nbytes
  nbytes="$(python3 -c 'import sys; print(len(sys.argv[1].encode("utf-8")))' "$name")"
  if [ "$nbytes" -lt 1 ] || [ "$nbytes" -gt 63 ]; then
    echo "ERROR: ${label} exceeds PostgreSQL 63-byte identifier limit (${nbytes} bytes)." >&2
    exit 1
  fi
}

if [ -z "$S3_KEY" ] || [ -z "$TARGET_DB" ]; then
  echo "ERROR: --key and --target-db are required." >&2
  exit 1
fi
validate_pg_ident "$TARGET_DB" "--target-db"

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

IS_PRIMARY_REPLACE="false"
if [ "$TARGET_DB" = "$PRIMARY_DB" ]; then
  IS_PRIMARY_REPLACE="true"
  if [ "$ALLOW_REPLACE_PRIMARY" != "true" ]; then
    echo "ERROR: Refusing to overwrite primary database '${PRIMARY_DB}' without --allow-replace-primary." >&2
    exit 1
  fi
  if [ "$ASSUME_YES" != "true" ]; then
    if [ ! -t 0 ]; then
      echo "ERROR: Refusing to replace primary database '${PRIMARY_DB}' non-interactively without --yes." >&2
      exit 1
    fi
    printf "WARNING: This will replace primary database '%s' (via temp DB + rename swap, retaining old DB).\n" "$PRIMARY_DB" >&2
    read -r -p "Type the exact database name '${PRIMARY_DB}' to confirm: " CONFIRM_DB
    if [ "$CONFIRM_DB" != "$PRIMARY_DB" ]; then
      echo "ERROR: Confirmation did not match '${PRIMARY_DB}'. Aborting without changes." >&2
      exit 1
    fi
  fi
fi

# SQL helpers (psql variable interpolation via stdin; zero nested shell SQL quoting).
db_exists() {
  local name="$1"
  local out
  out="$(docker compose "${COMPOSE_ARGS[@]}" exec -T db \
    sh -c 'psql -tA -v ON_ERROR_STOP=1 -v target_db="$1" -U "$POSTGRES_USER" -d postgres' \
    -- "$name" <<'EOSQL' | tr -d '\r[:space:]'
SELECT 1 FROM pg_database WHERE datname = :'target_db';
EOSQL
)"
  [ "$out" = "1" ]
}

terminate_db_sessions() {
  local name="$1"
  docker compose "${COMPOSE_ARGS[@]}" exec -T db \
    sh -c 'psql -v ON_ERROR_STOP=1 -v target_db="$1" -U "$POSTGRES_USER" -d postgres' \
    -- "$name" >/dev/null <<'EOSQL'
SELECT pg_terminate_backend(pid)
FROM pg_stat_activity
WHERE datname = :'target_db' AND pid <> pg_backend_pid();
EOSQL
}

create_db() {
  local name="$1"
  docker compose "${COMPOSE_ARGS[@]}" exec -T db \
    sh -c 'psql -v ON_ERROR_STOP=1 -v target_db="$1" -U "$POSTGRES_USER" -d postgres' \
    -- "$name" <<'EOSQL'
CREATE DATABASE :"target_db";
EOSQL
}

drop_db_if_exists() {
  local name="$1"
  docker compose "${COMPOSE_ARGS[@]}" exec -T db \
    sh -c 'psql -v ON_ERROR_STOP=1 -v target_db="$1" -U "$POSTGRES_USER" -d postgres' \
    -- "$name" <<'EOSQL'
DROP DATABASE IF EXISTS :"target_db";
EOSQL
}

rename_db() {
  local from_db="$1"
  local to_db="$2"
  docker compose "${COMPOSE_ARGS[@]}" exec -T db \
    sh -c 'psql -v ON_ERROR_STOP=1 -v from_db="$1" -v to_db="$2" -U "$POSTGRES_USER" -d postgres' \
    -- "$from_db" "$to_db" <<'EOSQL'
ALTER DATABASE :"from_db" RENAME TO :"to_db";
EOSQL
}

wait_backend_ready() {
  local attempts="${HEALTH_READY_ATTEMPTS:-30}"
  local i
  for i in $(seq 1 "$attempts"); do
    if docker compose "${COMPOSE_ARGS[@]}" exec -T backend \
      python -c "import urllib.request; r = urllib.request.urlopen('http://localhost:8000/health/ready', timeout=3); assert r.status == 200" \
      >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
  done
  return 1
}

print_manual_rollback_commands() {
  local failed_name="${PRIMARY_DB:0:35}_fail_${NONCE:-manual}"
  cat >&2 <<EOF

Manual rollback commands (run only if you want to revert to '${PREV_DB}'):
  docker compose ${COMPOSE_ARGS[*]} stop backend worker
  docker compose ${COMPOSE_ARGS[*]} exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -v p="\$1" -v old="\$2" -v fail="\$3" -U "\$POSTGRES_USER" -d postgres' -- '${PRIMARY_DB}' '${PREV_DB}' '${failed_name}' <<'EOSQL'
SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname IN (:'p', :'old') AND pid <> pg_backend_pid();
ALTER DATABASE :"p" RENAME TO :"fail";
ALTER DATABASE :"old" RENAME TO :"p";
EOSQL
  docker compose ${COMPOSE_ARGS[*]} start backend worker
EOF
}

TMP_DIR="$(mktemp -d)"
chmod 700 "$TMP_DIR"

NONCE=""
STAGE_DB="$TARGET_DB"
PREV_DB=""
FAILED_DB=""
DB_TOUCHED="0"
SERVICES_STOPPED="0"
HEALTH_PASSED="0"
DRILL_PASSED="0"
IN_CLEANUP="0"
SIGNAL_RC=""

cleanup_and_rollback() {
  local rc=$?
  if [ "$IN_CLEANUP" = "1" ]; then
    return 0
  fi
  IN_CLEANUP="1"
  trap '' INT TERM
  if [ -n "$SIGNAL_RC" ]; then
    rc="$SIGNAL_RC"
  fi

  set +e
  if [ "$IS_PRIMARY_REPLACE" = "true" ] && [ "$DB_TOUCHED" = "1" ] && [ "$HEALTH_PASSED" != "1" ]; then
    echo "WARN: Primary replacement did not reach healthy state; inspecting pg_database for rollback..." >&2
    local has_primary="0" has_prev="0" has_temp="0"
    db_exists "$PRIMARY_DB" && has_primary="1"
    if [ -n "$PREV_DB" ]; then
      db_exists "$PREV_DB" && has_prev="1"
    fi
    if [ -n "$STAGE_DB" ] && [ "$STAGE_DB" != "$PRIMARY_DB" ]; then
      db_exists "$STAGE_DB" && has_temp="1"
    fi

    if [ "$has_prev" = "1" ] && [ "$has_primary" = "0" ]; then
      echo "WARN: Partial swap detected ('${PREV_DB}' exists, '${PRIMARY_DB}' missing). Restoring '${PREV_DB}' -> '${PRIMARY_DB}'..." >&2
      if [ "$SERVICES_STOPPED" = "0" ]; then
        docker compose "${COMPOSE_ARGS[@]}" stop backend worker >/dev/null 2>&1 || true
        SERVICES_STOPPED="1"
      fi
      terminate_db_sessions "$PREV_DB" || true
      rename_db "$PREV_DB" "$PRIMARY_DB" || echo "ERROR: Failed to rename '${PREV_DB}' back to '${PRIMARY_DB}'!" >&2
      if [ "$has_temp" = "1" ]; then
        terminate_db_sessions "$STAGE_DB" || true
        drop_db_if_exists "$STAGE_DB" || echo "WARN: Failed to drop temp database '${STAGE_DB}'." >&2
      fi
    elif [ "$has_prev" = "1" ] && [ "$has_primary" = "1" ]; then
      echo "WARN: Post-swap health check failed or interrupted (both '${PRIMARY_DB}' and '${PREV_DB}' exist). Rolling back..." >&2
      docker compose "${COMPOSE_ARGS[@]}" stop backend worker >/dev/null 2>&1 || true
      SERVICES_STOPPED="1"
      terminate_db_sessions "$PRIMARY_DB" || true
      terminate_db_sessions "$PREV_DB" || true
      local move_to="$STAGE_DB"
      if [ "$has_temp" = "1" ]; then
        move_to="$FAILED_DB"
      fi
      if rename_db "$PRIMARY_DB" "$move_to"; then
        if rename_db "$PREV_DB" "$PRIMARY_DB"; then
          terminate_db_sessions "$move_to" || true
          drop_db_if_exists "$move_to" || echo "WARN: Failed to drop failed restored database '${move_to}'." >&2
        else
          echo "ERROR: Failed to rename '${PREV_DB}' back to '${PRIMARY_DB}'!" >&2
        fi
      else
        echo "ERROR: Failed to move failed database '${PRIMARY_DB}' to '${move_to}'!" >&2
      fi
    elif [ "$has_prev" = "0" ] && [ "$has_temp" = "1" ]; then
      echo "WARN: Pre-swap failure detected ('${PRIMARY_DB}' untouched). Dropping temp database '${STAGE_DB}'..." >&2
      terminate_db_sessions "$STAGE_DB" || true
      drop_db_if_exists "$STAGE_DB" || echo "WARN: Failed to drop temp database '${STAGE_DB}'." >&2
    fi

    if [ "$SERVICES_STOPPED" = "1" ]; then
      echo "WARN: Restarting backend and worker on original '${PRIMARY_DB}'..." >&2
      docker compose "${COMPOSE_ARGS[@]}" start backend worker >/dev/null 2>&1 || \
        echo "ERROR: Failed to restart backend/worker!" >&2
    fi
  elif [ "$IS_PRIMARY_REPLACE" != "true" ] && [ "$DB_TOUCHED" = "1" ] && [ "$DRILL_PASSED" != "1" ]; then
    echo "WARN: Drill restore failed; dropping incomplete drill database '${STAGE_DB}'..." >&2
    terminate_db_sessions "$STAGE_DB" || true
    drop_db_if_exists "$STAGE_DB" || echo "WARN: Failed to drop drill database '${STAGE_DB}'." >&2
  fi

  # Temp dir cleanup only — never removes Docker/database volumes.
  rm -rf "$TMP_DIR" || true
  exit "$rc"
}

on_signal() {
  SIGNAL_RC="$1"
  exit "$SIGNAL_RC"
}

trap cleanup_and_rollback EXIT
trap 'on_signal 130' INT
trap 'on_signal 143' TERM

if [ "$IS_PRIMARY_REPLACE" = "true" ]; then
  NONCE="$(python3 -c 'import secrets; print(secrets.token_hex(4))')"
  STAGE_DB="${PRIMARY_DB:0:35}_rtmp_${NONCE}"
  PREV_DB="${PRIMARY_DB:0:35}_prev_${NONCE}"
  FAILED_DB="${PRIMARY_DB:0:35}_fail_${NONCE}"
  validate_pg_ident "$STAGE_DB" "derived temp DB"
  validate_pg_ident "$PREV_DB" "derived previous DB"
  validate_pg_ident "$FAILED_DB" "derived failed DB"
fi

DUMP_NAME="$(basename "$S3_KEY")"
DUMP_PATH="${TMP_DIR}/${DUMP_NAME}"
SHA_PATH="${DUMP_PATH}.sha256"

echo "[1/6] Downloading backup and checksum sidecar from s3://${S3_BUCKET}/${S3_KEY}..."
aws s3 cp "s3://${S3_BUCKET}/${S3_KEY}" "$DUMP_PATH" \
  --region "$S3_REGION" --only-show-errors
aws s3 cp "s3://${S3_BUCKET}/${S3_KEY}.sha256" "$SHA_PATH" \
  --region "$S3_REGION" --only-show-errors

echo "[2/6] Verifying SHA-256 database dump checksum BEFORE touching PostgreSQL..."
SHA_FILE_NAME="$(awk '{print $2}' "$SHA_PATH" | sed 's/^\*//; s/\r$//')"
if [ "$(wc -l < "$SHA_PATH")" -ne 1 ] || [ "$SHA_FILE_NAME" != "$DUMP_NAME" ]; then
  echo "ERROR: Checksum sidecar must contain one line matching '${DUMP_NAME}' (got '${SHA_FILE_NAME}')." >&2
  exit 1
fi
(cd "$TMP_DIR" && sha256sum -c "${DUMP_NAME}.sha256")

echo "[3/6] Creating empty staging database '${STAGE_DB}' (live services remain running)..."
if db_exists "$STAGE_DB"; then
  echo "ERROR: Target/temp database '${STAGE_DB}' already exists; aborting." >&2
  exit 1
fi
if [ "$IS_PRIMARY_REPLACE" = "true" ]; then
  if db_exists "$PREV_DB"; then
    echo "ERROR: Previous database name '${PREV_DB}' already exists; aborting." >&2
    exit 1
  fi
  if db_exists "$FAILED_DB"; then
    echo "ERROR: Failed database name '${FAILED_DB}' already exists; aborting." >&2
    exit 1
  fi
fi
DB_TOUCHED="1"
create_db "$STAGE_DB"

# Provision vector extension and the 4 least-privilege roles on the freshly created empty DB.
docker compose "${COMPOSE_ARGS[@]}" exec -T db \
  sh -c 'POSTGRES_DB="$1" bash /docker-entrypoint-initdb.d/01-init-roles.sh' \
  -- "$STAGE_DB"

echo "[4/6] Restoring dump into '${STAGE_DB}' as container superuser..."
docker compose "${COMPOSE_ARGS[@]}" exec -T db \
  sh -c 'pg_restore -U "$POSTGRES_USER" -d "$1" --exit-on-error --single-transaction' \
  -- "$STAGE_DB" < "$DUMP_PATH"

echo "[5/6] Asserting extension, 26 FORCE RLS tables, and 6 SECURITY DEFINER owners on '${STAGE_DB}'..."
HAS_VECTOR="$(docker compose "${COMPOSE_ARGS[@]}" exec -T db \
  sh -c 'psql -tA -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$1"' \
  -- "$STAGE_DB" <<'EOSQL' | tr -d '\r[:space:]'
SELECT count(*) FROM pg_extension WHERE extname = 'vector';
EOSQL
)"
if [ "$HAS_VECTOR" != "1" ]; then
  echo "FAIL: Expected pgvector extension 'vector' to exist (found count=${HAS_VECTOR})." >&2
  exit 1
fi

FORCE_RLS_COUNT="$(docker compose "${COMPOSE_ARGS[@]}" exec -T db \
  sh -c 'psql -tA -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$1"' \
  -- "$STAGE_DB" <<'EOSQL' | tr -d '\r[:space:]'
SELECT count(*)
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relforcerowsecurity;
EOSQL
)"
if [ "$FORCE_RLS_COUNT" != "26" ]; then
  echo "FAIL: Expected 26 FORCE ROW LEVEL SECURITY tables in public, found ${FORCE_RLS_COUNT}." >&2
  exit 1
fi

SECDEF_ROWS="$(docker compose "${COMPOSE_ARGS[@]}" exec -T db \
  sh -c 'psql -tA -F "," -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$1"' \
  -- "$STAGE_DB" <<'EOSQL' | tr -d '\r'
SELECT p.proname, pg_get_userbyid(p.proowner)
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = 'public' AND p.prosecdef
ORDER BY p.proname;
EOSQL
)"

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

if [ "$IS_PRIMARY_REPLACE" = "true" ]; then
  echo "[6/6] Stopping backend & worker, swapping databases, and verifying /health/ready..."
  docker compose "${COMPOSE_ARGS[@]}" stop backend worker
  SERVICES_STOPPED="1"

  terminate_db_sessions "$PRIMARY_DB"
  terminate_db_sessions "$STAGE_DB"

  rename_db "$PRIMARY_DB" "$PREV_DB"
  rename_db "$STAGE_DB" "$PRIMARY_DB"

  docker compose "${COMPOSE_ARGS[@]}" start backend worker

  if ! wait_backend_ready; then
    echo "FAIL: backend /health/ready did not pass after swap; triggering rollback..." >&2
    exit 1
  fi
  HEALTH_PASSED="1"
  echo "Swap succeeded and backend /health/ready PASSED."
  echo "Old database retained as '${PREV_DB}'. Drop it ONLY after you verify everything works:"
  echo "  docker compose ${COMPOSE_ARGS[*]} exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -v old=\"\$1\" -U \"\$POSTGRES_USER\" -d postgres' -- '${PREV_DB}' <<< 'DROP DATABASE :\"old\";'"
else
  DRILL_PASSED="1"
  echo "[6/6] Drill restore and assertions PASSED cleanly for database '${STAGE_DB}' (primary untouched)."
fi

if [ "$RUN_VERIFY_STORAGE_CHECKSUMS" = "true" ]; then
  echo "Running separate DB-to-S3 application object-storage checksum verification..."
  if ! docker compose "${COMPOSE_ARGS[@]}" exec -T backend \
    python -m app.storage.recovery --verify-checksums; then
    echo "ERROR: Application object-storage checksum verification FAILED after healthy swap." >&2
    echo "NOT rolling back automatically." >&2
    if [ "$IS_PRIMARY_REPLACE" = "true" ]; then
      print_manual_rollback_commands
    fi
    exit 1
  fi
fi
