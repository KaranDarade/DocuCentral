#!/usr/bin/env bash
set -euo pipefail

# Remote staging end-to-end smoke check (synthetic data only, zero emails sent).
# Usage:
#   BASE_URL="https://staging.example.com" ./deploy/scripts/staging-smoke.sh

BASE_URL="${BASE_URL:-http://127.0.0.1:3000}"
COOKIE_JAR="$(mktemp)"
PDF_TMP="$(mktemp --suffix=.pdf)"
trap 'rm -f "$COOKIE_JAR" "$PDF_TMP"' EXIT

echo "[1/7] Liveness & readiness..."
curl -fsS "${BASE_URL}/health" | grep -q '"status":"ok"'
curl -fsS "${BASE_URL}/health/ready" | grep -q '"database":"connected"'

RAND_TAG="$(date +%s)-$$"
EMAIL="smoke-${RAND_TAG}@example.invalid"
PASS="SmokeTestPassword!123"

echo "[2/7] Register synthetic smoke user..."
REG_STATUS="$(curl -sS -o /dev/null -w "%{http_code}" -c "$COOKIE_JAR" \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d "{\"email\":\"${EMAIL}\",\"full_name\":\"Staging Smoke\",\"password\":\"${PASS}\"}" \
  "${BASE_URL}/api/v1/auth/register")"
test "$REG_STATUS" = "201"

echo "[3/7] Create isolated test organization..."
ORG_JSON="$(curl -fsS -b "$COOKIE_JAR" -c "$COOKIE_JAR" \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d "{\"name\":\"Smoke Org ${RAND_TAG}\"}" \
  "${BASE_URL}/api/v1/organizations")"
ORG_ID="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])' <<<"$ORG_JSON")"
test -n "$ORG_ID"

echo "[4/7] Upload synthetic invoice PDF..."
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

echo "[5/7] Verify inline framing & attachment download headers..."
INLINE_HDR="$(curl -fsS -D - -o /dev/null -b "$COOKIE_JAR" \
  -H "X-Organization-Id: ${ORG_ID}" \
  "${BASE_URL}/api/v1/documents/${DOC_ID}/download?inline=true")"
echo "$INLINE_HDR" | grep -qi "^x-frame-options: SAMEORIGIN"

ATTACH_HDR="$(curl -fsS -D - -o /dev/null -b "$COOKIE_JAR" \
  -H "X-Organization-Id: ${ORG_ID}" \
  "${BASE_URL}/api/v1/documents/${DOC_ID}/download")"
echo "$ATTACH_HDR" | grep -qi "^x-frame-options: DENY"

echo "[6/7] Poll worker completion (up to 45s)..."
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

echo "[7/7] Clean up synthetic test document..."
curl -fsS -X DELETE -b "$COOKIE_JAR" \
  -H "X-Requested-With: XMLHttpRequest" \
  -H "X-Organization-Id: ${ORG_ID}" \
  "${BASE_URL}/api/v1/documents/${DOC_ID}" >/dev/null

echo "Staging smoke checks PASSED cleanly (org=${ORG_ID}, doc=${DOC_ID})."
