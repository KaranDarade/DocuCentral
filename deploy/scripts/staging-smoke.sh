#!/usr/bin/env bash
set -euo pipefail

# Remote staging end-to-end smoke check (synthetic data only, zero emails sent).
# Residual test data note:
#   The API has no supported self-delete endpoint for users or organizations, so the
#   synthetic smoke user (smoke-<tag>@example.invalid) and organization created below
#   remain as residual records after cleanup of the smoke document.
#
# Usage:
#   BASE_URL="https://staging.example.com" ./deploy/scripts/staging-smoke.sh

BASE_URL="${BASE_URL:-http://127.0.0.1:3000}"
COOKIE_JAR="$(mktemp)"
PDF_TMP="$(mktemp --suffix=.pdf)"
CREATED_EMAIL=""
CREATED_ORG_ID=""
CREATED_DOC_ID=""
DOC_DELETED="0"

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
  rm -f "$COOKIE_JAR" "$PDF_TMP" || true
  if [ -n "$CREATED_ORG_ID" ] || [ -n "$CREATED_EMAIL" ]; then
    echo "NOTE: Residual synthetic smoke records (no API delete endpoint): email=${CREATED_EMAIL:-none} org=${CREATED_ORG_ID:-none}" >&2
  fi
  exit "$rc"
}
trap cleanup EXIT

echo "[1/8] Liveness & readiness..."
curl -fsS "${BASE_URL}/health" | grep -q '"status":"ok"'
curl -fsS "${BASE_URL}/health/ready" | grep -q '"database":"connected"'

echo "[2/8] Verify frontend security headers on /login..."
LOGIN_HDR="$(curl -fsS -D - -o /dev/null "${BASE_URL}/login" | tr -d '\r')"
CSP_LINE="$(echo "$LOGIN_HDR" | grep -i "^content-security-policy:" | head -n 1 || true)"
test -n "$CSP_LINE"
echo "$CSP_LINE" | grep -qi "default-src 'self'"
echo "$CSP_LINE" | grep -qi "frame-ancestors 'none'"
echo "$CSP_LINE" | grep -qi "object-src 'none'"
echo "$CSP_LINE" | grep -qi "img-src 'self' blob:"
! echo "$CSP_LINE" | grep -qi "'unsafe-eval'"
echo "$LOGIN_HDR" | grep -qi "^x-frame-options:[[:space:]]*DENY[[:space:]]*$"
PERM_LINE="$(echo "$LOGIN_HDR" | grep -i "^permissions-policy:" | head -n 1 || true)"
test -n "$PERM_LINE"
echo "$PERM_LINE" | grep -qi "camera=()"
echo "$PERM_LINE" | grep -qi "microphone=()"
echo "$PERM_LINE" | grep -qi "geolocation=()"
echo "$LOGIN_HDR" | grep -qi "^referrer-policy:[[:space:]]*strict-origin-when-cross-origin[[:space:]]*$"
echo "$LOGIN_HDR" | grep -qi "^x-content-type-options:[[:space:]]*nosniff[[:space:]]*$"
if [[ "$BASE_URL" == https://* ]]; then
  echo "$LOGIN_HDR" | grep -qi "^strict-transport-security:.*max-age="
else
  echo "  (note: skipping Strict-Transport-Security assertion for non-HTTPS BASE_URL)"
fi

RAND_TAG="$(date +%s)-$$"
EMAIL="smoke-${RAND_TAG}@example.invalid"
PASS="SmokeTestPassword!123"

echo "[3/8] Register synthetic smoke user..."
REG_STATUS="$(curl -sS -o /dev/null -w "%{http_code}" -c "$COOKIE_JAR" \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d "{\"email\":\"${EMAIL}\",\"full_name\":\"Staging Smoke\",\"password\":\"${PASS}\"}" \
  "${BASE_URL}/api/v1/auth/register")"
test "$REG_STATUS" = "201"
CREATED_EMAIL="$EMAIL"

echo "[4/8] Create isolated test organization..."
ORG_JSON="$(curl -fsS -b "$COOKIE_JAR" -c "$COOKIE_JAR" \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d "{\"name\":\"Smoke Org ${RAND_TAG}\"}" \
  "${BASE_URL}/api/v1/organizations")"
ORG_ID="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])' <<<"$ORG_JSON")"
test -n "$ORG_ID"
CREATED_ORG_ID="$ORG_ID"

echo "[5/8] Upload synthetic invoice PDF..."
cat >"$PDF_TMP" <<'EOF'
%PDF-1.4
1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj
2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj
3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R >> endobj
4 0 obj << /Length 106 >>
stream
BT /F1 12 Tf 72 720 Td (Vendor: Smoke Supply Invoice Number: SMK-101 Subtotal: $100.00 Tax: $10.00 Total: $110.00) Tj ET
endstream endobj
%%EOF
EOF

DOC_JSON="$(curl -fsS -b "$COOKIE_JAR" \
  -H "X-Requested-With: XMLHttpRequest" \
  -H "X-Organization-Id: ${ORG_ID}" \
  -F "title=Staging Smoke Invoice ${RAND_TAG}" \
  -F "file=@${PDF_TMP};type=application/pdf" \
  "${BASE_URL}/api/v1/documents")"
DOC_ID="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])' <<<"$DOC_JSON")"
test -n "$DOC_ID"
CREATED_DOC_ID="$DOC_ID"

echo "[6/8] Verify inline framing & attachment download headers..."
INLINE_HDR="$(curl -fsS -D - -o /dev/null -b "$COOKIE_JAR" \
  -H "X-Organization-Id: ${ORG_ID}" \
  "${BASE_URL}/api/v1/documents/${DOC_ID}/download?inline=true" | tr -d '\r')"
echo "$INLINE_HDR" | grep -qi "^x-frame-options:[[:space:]]*SAMEORIGIN[[:space:]]*$"

ATTACH_HDR="$(curl -fsS -D - -o /dev/null -b "$COOKIE_JAR" \
  -H "X-Organization-Id: ${ORG_ID}" \
  "${BASE_URL}/api/v1/documents/${DOC_ID}/download" | tr -d '\r')"
echo "$ATTACH_HDR" | grep -qi "^x-frame-options:[[:space:]]*DENY[[:space:]]*$"

echo "[7/8] Poll worker completion (up to 45s)..."
DONE="0"
for _ in $(seq 1 45); do
  ST="$(curl -fsS -b "$COOKIE_JAR" -H "X-Organization-Id: ${ORG_ID}" \
    "${BASE_URL}/api/v1/documents/${DOC_ID}" \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["status"])')"
  if [ "$ST" = "validated" ] || [ "$ST" = "needs_review" ] || [ "$ST" = "approved" ]; then
    DONE="1"
    break
  fi
  sleep 1
done
test "$DONE" = "1"

echo "[8/8] Clean up synthetic test document..."
curl -fsS -X DELETE -b "$COOKIE_JAR" \
  -H "X-Requested-With: XMLHttpRequest" \
  -H "X-Organization-Id: ${ORG_ID}" \
  "${BASE_URL}/api/v1/documents/${DOC_ID}" >/dev/null
DOC_DELETED="1"

echo "Staging smoke checks PASSED cleanly (org=${ORG_ID}, doc=${DOC_ID})."
