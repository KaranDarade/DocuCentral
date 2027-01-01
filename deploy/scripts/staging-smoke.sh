#!/usr/bin/env bash
set -euo pipefail

# Remote staging end-to-end smoke check (synthetic data only, zero emails sent).
# Residual test data note:
#   The API has no supported self-delete endpoint for users or organizations, so the
#   synthetic smoke user (smoke-<tag>@example.com) and organization created below
#   remain as residual records after cleanup of the smoke document.
#
# Usage:
#   BASE_URL="https://staging.example.com" ./deploy/scripts/staging-smoke.sh

BASE_URL="${BASE_URL:-http://127.0.0.1:3000}"
COOKIE_JAR="$(mktemp)"
PDF_TMP="$(mktemp --suffix=.pdf)"
BODY_TMP="$(mktemp)"
HDR_TMP="$(mktemp)"
CREATED_EMAIL=""
CREATED_ORG_ID=""
CREATED_DOC_ID=""
DOC_DELETED="0"

fail() {
  echo "ERROR: $*" >&2
  exit 1
}

http_call() {
  local desc="$1"
  local expected="$2"
  shift 2
  local status
  if ! status="$(curl -sS -D "$HDR_TMP" -o "$BODY_TMP" -w "%{http_code}" "$@")"; then
    fail "${desc}: request failed (curl error)."
  fi
  if [ "$status" != "$expected" ]; then
    local snippet
    snippet="$(tr '\r\n' ' ' <"$BODY_TMP" | cut -c1-300)"
    fail "${desc}: expected HTTP ${expected}, got HTTP ${status}. Response: ${snippet}"
  fi
}

cleanup() {
  local rc=$?
  # Never let cleanup errors mask the original smoke-test exit code.
  if [ -n "$CREATED_DOC_ID" ] && [ "$DOC_DELETED" != "1" ] && [ -n "$CREATED_ORG_ID" ] && [ -s "$COOKIE_JAR" ]; then
    if curl -fsS -X DELETE -b "$COOKIE_JAR" \
      -H "X-Requested-With: XMLHttpRequest" \
      -H "X-Organization-Id: ${CREATED_ORG_ID}" \
      "${BASE_URL}/api/v1/documents/${CREATED_DOC_ID}" >/dev/null 2>&1; then
      DOC_DELETED="1"
    else
      echo "WARN: Cleanup failed for synthetic document id=${CREATED_DOC_ID} (org=${CREATED_ORG_ID})." >&2
    fi
  fi
  rm -f "$COOKIE_JAR" "$PDF_TMP" "$BODY_TMP" "$HDR_TMP" || true
  if [ -n "$CREATED_ORG_ID" ] || [ -n "$CREATED_EMAIL" ]; then
    echo "NOTE: Residual synthetic smoke records (no API delete endpoint): email=${CREATED_EMAIL:-none} org=${CREATED_ORG_ID:-none}" >&2
  fi
  exit "$rc"
}
trap cleanup EXIT

echo "[1/8] Liveness & readiness..."
http_call "GET /health" "200" "${BASE_URL}/health"
grep -q '"status":"ok"' "$BODY_TMP" || fail "GET /health: unexpected body: $(tr '\r\n' ' ' <"$BODY_TMP" | cut -c1-300)"
http_call "GET /health/ready" "200" "${BASE_URL}/health/ready"
grep -q '"database":"connected"' "$BODY_TMP" || fail "GET /health/ready: unexpected body: $(tr '\r\n' ' ' <"$BODY_TMP" | cut -c1-300)"

echo "[2/8] Verify frontend security headers on /login..."
http_call "GET /login" "200" "${BASE_URL}/login"
LOGIN_HDR="$(tr -d '\r' <"$HDR_TMP")"
CSP_LINE="$(echo "$LOGIN_HDR" | grep -i "^content-security-policy:" | head -n 1 || true)"
[ -n "$CSP_LINE" ] || fail "GET /login: missing Content-Security-Policy header."
echo "$CSP_LINE" | grep -qi "default-src 'self'" || fail "GET /login: CSP missing default-src 'self'."
echo "$CSP_LINE" | grep -qi "frame-ancestors 'none'" || fail "GET /login: CSP missing frame-ancestors 'none'."
echo "$CSP_LINE" | grep -qi "object-src 'none'" || fail "GET /login: CSP missing object-src 'none'."
echo "$CSP_LINE" | grep -qi "img-src 'self' blob:" || fail "GET /login: CSP missing img-src 'self' blob:."
! echo "$CSP_LINE" | grep -qi "'unsafe-eval'" || fail "GET /login: CSP unexpectedly contains 'unsafe-eval'."
echo "$LOGIN_HDR" | grep -qi "^x-frame-options:[[:space:]]*DENY[[:space:]]*$" || fail "GET /login: missing or invalid X-Frame-Options (expected DENY)."
PERM_LINE="$(echo "$LOGIN_HDR" | grep -i "^permissions-policy:" | head -n 1 || true)"
[ -n "$PERM_LINE" ] || fail "GET /login: missing Permissions-Policy header."
echo "$PERM_LINE" | grep -qi "camera=()" || fail "GET /login: Permissions-Policy missing camera=()."
echo "$PERM_LINE" | grep -qi "microphone=()" || fail "GET /login: Permissions-Policy missing microphone=()."
echo "$PERM_LINE" | grep -qi "geolocation=()" || fail "GET /login: Permissions-Policy missing geolocation=()."
echo "$LOGIN_HDR" | grep -qi "^referrer-policy:[[:space:]]*strict-origin-when-cross-origin[[:space:]]*$" || fail "GET /login: missing or invalid Referrer-Policy."
echo "$LOGIN_HDR" | grep -qi "^x-content-type-options:[[:space:]]*nosniff[[:space:]]*$" || fail "GET /login: missing or invalid X-Content-Type-Options (expected nosniff)."
if [[ "$BASE_URL" == https://* ]]; then
  echo "$LOGIN_HDR" | grep -qi "^strict-transport-security:.*max-age=" || fail "GET /login: missing Strict-Transport-Security header on HTTPS."
else
  echo "  (note: skipping Strict-Transport-Security assertion for non-HTTPS BASE_URL)"
fi

RAND_TAG="$(date +%s)-$$"
EMAIL="smoke-${RAND_TAG}@example.com"
PASS="SmokeTestPassword!123"

echo "[3/8] Register synthetic smoke user..."
http_call "POST /api/v1/auth/register" "201" -c "$COOKIE_JAR" \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d "{\"email\":\"${EMAIL}\",\"full_name\":\"Staging Smoke\",\"password\":\"${PASS}\"}" \
  "${BASE_URL}/api/v1/auth/register"
CREATED_EMAIL="$EMAIL"

echo "[4/8] Create isolated test organization..."
http_call "POST /api/v1/organizations" "201" -b "$COOKIE_JAR" -c "$COOKIE_JAR" \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d "{\"name\":\"Smoke Org ${RAND_TAG}\"}" \
  "${BASE_URL}/api/v1/organizations"
ORG_ID="$(python3 -c 'import json,sys; print(json.load(sys.stdin).get("id",""))' <"$BODY_TMP")"
[ -n "$ORG_ID" ] || fail "POST /api/v1/organizations: response missing id."
CREATED_ORG_ID="$ORG_ID"

echo "[5/8] Upload synthetic invoice PDF..."
python3 - "$PDF_TMP" <<'PY' || fail "Failed to generate synthetic PDF."
import sys

out_path = sys.argv[1]
stream = (
    b"BT /F1 12 Tf 72 720 Td "
    b"(Vendor: Smoke Supply Invoice Number: SMK-101 "
    b"Subtotal: $100.00 Tax: $10.00 Total: $110.00) Tj ET"
)
parts = [
    b"%PDF-1.4\n",
    b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
    b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
    (
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n"
    ),
    (
        b"4 0 obj << /Length "
        + str(len(stream)).encode("ascii")
        + b" >>\nstream\n"
        + stream
        + b"\nendstream endobj\n"
    ),
    b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
]
body = bytearray()
offsets = [0]
for part in parts:
    if part.startswith(b"%PDF"):
        body.extend(part)
        continue
    offsets.append(len(body))
    body.extend(part)
xref_start = len(body)
body.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
body.extend(b"0000000000 65535 f \n")
for off in offsets[1:]:
    body.extend(f"{off:010d} 00000 n \n".encode("ascii"))
body.extend(
    f"trailer << /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_start}\n%%EOF\n".encode(
        "ascii"
    )
)
with open(out_path, "wb") as f:
    f.write(body)
PY

http_call "POST /api/v1/documents" "201" -b "$COOKIE_JAR" \
  -H "X-Requested-With: XMLHttpRequest" \
  -H "X-Organization-Id: ${ORG_ID}" \
  -F "title=Staging Smoke Invoice ${RAND_TAG}" \
  -F "file=@${PDF_TMP};type=application/pdf" \
  "${BASE_URL}/api/v1/documents"
DOC_ID="$(python3 -c 'import json,sys; print(json.load(sys.stdin).get("id",""))' <"$BODY_TMP")"
[ -n "$DOC_ID" ] || fail "POST /api/v1/documents: response missing id."
CREATED_DOC_ID="$DOC_ID"

echo "[6/8] Verify inline framing & attachment download headers..."
http_call "GET /api/v1/documents/${DOC_ID}/download?inline=true" "200" -b "$COOKIE_JAR" \
  -H "X-Organization-Id: ${ORG_ID}" \
  "${BASE_URL}/api/v1/documents/${DOC_ID}/download?inline=true"
INLINE_HDR="$(tr -d '\r' <"$HDR_TMP")"
echo "$INLINE_HDR" | grep -qi "^x-frame-options:[[:space:]]*SAMEORIGIN[[:space:]]*$" || fail "Inline download: missing or invalid X-Frame-Options (expected SAMEORIGIN)."

http_call "GET /api/v1/documents/${DOC_ID}/download" "200" -b "$COOKIE_JAR" \
  -H "X-Organization-Id: ${ORG_ID}" \
  "${BASE_URL}/api/v1/documents/${DOC_ID}/download"
ATTACH_HDR="$(tr -d '\r' <"$HDR_TMP")"
echo "$ATTACH_HDR" | grep -qi "^x-frame-options:[[:space:]]*DENY[[:space:]]*$" || fail "Attachment download: missing or invalid X-Frame-Options (expected DENY)."

echo "[7/8] Poll worker completion (up to 45s)..."
DONE="0"
ST=""
LAST_ERR=""
for _ in $(seq 1 45); do
  http_call "GET /api/v1/documents/${DOC_ID}" "200" -b "$COOKIE_JAR" \
    -H "X-Organization-Id: ${ORG_ID}" \
    "${BASE_URL}/api/v1/documents/${DOC_ID}"
  POLL_INFO="$(python3 -c '
import json, sys
d = json.load(sys.stdin)
st = d.get("status") or "unknown"
err = (d.get("last_error") or "").replace("\r", " ").replace("\n", " ")[:240]
print(f"{st} {err}")
' <"$BODY_TMP")" || fail "GET /api/v1/documents/${DOC_ID}: failed to parse JSON response."
  read -r ST LAST_ERR <<<"$POLL_INFO"
  if [ "$ST" = "validated" ] || [ "$ST" = "needs_review" ] || [ "$ST" = "approved" ]; then
    DONE="1"
    break
  fi
  if [ "$ST" = "failed" ] || [ "$ST" = "rejected" ] || [ "$ST" = "archived" ]; then
    fail "Worker ended with document status=${ST}${LAST_ERR:+ (last_error: ${LAST_ERR})}."
  fi
  sleep 1
done
[ "$DONE" = "1" ] || fail "Timed out waiting for worker completion after 45s (last document status=${ST:-unknown}${LAST_ERR:+; last_error: ${LAST_ERR}})."

echo "[8/8] Clean up synthetic test document..."
http_call "DELETE /api/v1/documents/${DOC_ID}" "200" -X DELETE -b "$COOKIE_JAR" \
  -H "X-Requested-With: XMLHttpRequest" \
  -H "X-Organization-Id: ${ORG_ID}" \
  "${BASE_URL}/api/v1/documents/${DOC_ID}"
DOC_DELETED="1"

echo "Staging smoke checks PASSED cleanly (org=${ORG_ID}, doc=${DOC_ID}, status=${ST})."
