#!/usr/bin/env bash
set -euo pipefail

# Back up PostgreSQL (all 26 FORCE ROW LEVEL SECURITY tables) to private S3 via IAM role.
# Safe design:
# - Parses only allowlisted literal keys from .env via Python (NO `source .env`).
# - Runs pg_dump inside the `db` container as container POSTGRES_USER (SUPERUSER/BYPASSRLS)
#   so zero tenant rows are skipped by FORCE RLS and zero passwords appear in host argv/ps.
# - Uses native PostgreSQL custom format (`-Fc`, already compressed — never double-gzipped).
# - Uses collision-resistant filenames (UTC timestamp + PID + random hex) and checks that
#   neither the dump key nor checksum sidecar already exists in S3 before uploading.
# - Verifies SHA-256 and archive TOC locally before upload AND re-downloads both objects
#   from S3 after upload to verify end-to-end readability and integrity.
# - IMPORTANT: S3 Versioning is NOT WORM or immutable backup protection. Denying
#   s3:DeleteObject on backups/* prevents deletion, NOT s3:PutObject overwrite.
#
# Usage:
#   ./deploy/scripts/backup-postgres-s3.sh
#   ENV_FILE=/opt/docucentral/.env REPO_DIR=/opt/docucentral ./deploy/scripts/backup-postgres-s3.sh

REPO_DIR="${REPO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
ENV_FILE="${ENV_FILE:-${REPO_DIR}/.env}"
COMPOSE_ARGS=(-f "${REPO_DIR}/docker-compose.yml" -f "${REPO_DIR}/docker-compose.staging.yml" -f "${REPO_DIR}/docker-compose.aws.yml")

if [ ! -f "$ENV_FILE" ]; then
  echo "ERROR: Environment file not found: $ENV_FILE" >&2
  exit 1
fi

read -r S3_BUCKET S3_REGION < <(python3 - "$ENV_FILE" <<'PYEOF'
import sys

allow = {"S3_BUCKET", "S3_REGION"}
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
if not bucket:
    raise SystemExit("ERROR: S3_BUCKET is missing or empty in .env")
if any(ch.isspace() for ch in bucket) or any(ch.isspace() for ch in region):
    raise SystemExit("ERROR: S3_BUCKET / S3_REGION must not contain whitespace")
print(bucket, region)
PYEOF
)

TMP_DIR="$(mktemp -d)"
VERIFY_DIR="$(mktemp -d)"
chmod 700 "$TMP_DIR" "$VERIFY_DIR"
trap 'rm -rf "$TMP_DIR" "$VERIFY_DIR"' EXIT

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
NONCE="$(python3 -c 'import secrets; print(secrets.token_hex(4))')"
DUMP_NAME="docucentral_${STAMP}_$$_${NONCE}.dump"
DUMP_KEY="backups/postgres/${DUMP_NAME}"
SHA_KEY="${DUMP_KEY}.sha256"
DUMP_PATH="${TMP_DIR}/${DUMP_NAME}"
SHA_PATH="${DUMP_PATH}.sha256"

# Ensure destination keys do not already exist before creating/uploading
assert_s3_absent() {
  local key="$1"
  local err_file="${TMP_DIR}/head_err.txt"
  if aws s3api head-object --bucket "$S3_BUCKET" --key "$key" --region "$S3_REGION" >/dev/null 2>"$err_file"; then
    echo "ERROR: Destination S3 object already exists (refusing overwrite): s3://${S3_BUCKET}/${key}" >&2
    exit 1
  fi
  if ! grep -qiE "404|Not Found|NoSuchKey" "$err_file"; then
    echo "ERROR: Unexpected error checking S3 object existence for ${key}:" >&2
    cat "$err_file" >&2
    exit 1
  fi
}

echo "[1/5] Confirming S3 destination keys do not already exist..."
assert_s3_absent "$DUMP_KEY"
assert_s3_absent "$SHA_KEY"

echo "[2/5] Creating PostgreSQL custom-format dump (${DUMP_NAME})..."
# Executes using db container's own POSTGRES_USER / POSTGRES_DB (no password on host CLI).
docker compose "${COMPOSE_ARGS[@]}" exec -T db \
  sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom --no-sync' \
  > "$DUMP_PATH"

if [ ! -s "$DUMP_PATH" ]; then
  echo "ERROR: Dump file is empty: $DUMP_PATH" >&2
  exit 1
fi

echo "[3/5] Verifying local archive TOC and generating SHA-256 sidecar..."
docker compose "${COMPOSE_ARGS[@]}" exec -T db \
  pg_restore --list < "$DUMP_PATH" >/dev/null
(cd "$TMP_DIR" && sha256sum "$DUMP_NAME" > "${DUMP_NAME}.sha256")
(cd "$TMP_DIR" && sha256sum -c "${DUMP_NAME}.sha256" >/dev/null)
LOCAL_SHA="$(awk '{print $1}' "$SHA_PATH")"

echo "[4/5] Uploading dump and checksum sidecar to s3://${S3_BUCKET}/${DUMP_KEY}..."
aws s3 cp "$DUMP_PATH" "s3://${S3_BUCKET}/${DUMP_KEY}" \
  --region "$S3_REGION" --sse AES256 --only-show-errors
aws s3 cp "$SHA_PATH" "s3://${S3_BUCKET}/${SHA_KEY}" \
  --region "$S3_REGION" --sse AES256 --only-show-errors

echo "[5/5] Re-downloading from S3 to verify readability, checksum, and TOC..."
aws s3 cp "s3://${S3_BUCKET}/${DUMP_KEY}" "${VERIFY_DIR}/${DUMP_NAME}" \
  --region "$S3_REGION" --only-show-errors
aws s3 cp "s3://${S3_BUCKET}/${SHA_KEY}" "${VERIFY_DIR}/${DUMP_NAME}.sha256" \
  --region "$S3_REGION" --only-show-errors
(cd "$VERIFY_DIR" && sha256sum -c "${DUMP_NAME}.sha256" >/dev/null)
REMOTE_SHA="$(awk '{print $1}' "${VERIFY_DIR}/${DUMP_NAME}.sha256")"
if [ "$REMOTE_SHA" != "$LOCAL_SHA" ]; then
  echo "ERROR: Uploaded checksum mismatch (local=${LOCAL_SHA}, remote=${REMOTE_SHA})." >&2
  exit 1
fi
docker compose "${COMPOSE_ARGS[@]}" exec -T db \
  pg_restore --list < "${VERIFY_DIR}/${DUMP_NAME}" >/dev/null

echo "Backup uploaded and verified cleanly: s3://${S3_BUCKET}/${DUMP_KEY} (sha256=${REMOTE_SHA})"
