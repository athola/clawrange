#!/usr/bin/env bash
# Test the DeerFlow research layer.
set -euo pipefail
cd "$(dirname "$0")/../.."

# Source .env for port configuration
if [ -f .env ]; then
  ./scripts/check_env.sh .env || exit 1
  set -a
  . ./.env
  set +a
fi

# df_curl (authenticated calls) and df_answer (the reply's last AI message).
# shellcheck source=scripts/deerflow_api.sh
. ./scripts/deerflow_api.sh

PORT="${DEERFLOW_PORT:-2026}"
BASE="http://localhost:${PORT}"
PASS=0
FAIL=0

pass() { PASS=$((PASS + 1)); echo "  PASS: $1"; }
fail() { FAIL=$((FAIL + 1)); echo "  FAIL: $1"; }

echo "=== DeerFlow Tests ==="

# Test 1: Health check
echo ""
echo "Test 1: Health check"
if curl -sf --connect-timeout 5 --max-time 10 "${BASE}/health" >/dev/null 2>&1; then
  pass "DeerFlow is healthy at ${BASE}"
else
  fail "DeerFlow health check failed at ${BASE}"
  echo "  DeerFlow may not be running. Start with: ./scripts/start.sh --with-deerflow"
  exit 1
fi

# Test 2: Models endpoint
echo ""
echo "Test 2: Available models"
RESPONSE=$(df_curl -sf --connect-timeout 5 --max-time 10 "${BASE}/api/models" 2>/dev/null) || RESPONSE=""
if [ -n "$RESPONSE" ] && grep -qi "openrouter\|researcher\|writer" <<<"$RESPONSE"; then
  pass "Models endpoint returned OpenRouter-configured models"
else
  fail "Models endpoint did not return expected configuration"
  echo "  Response: $(echo "$RESPONSE" | head -c 300)"
fi

# Test 3: Research request
echo ""
echo "Test 3: Research request (may take 30-60 seconds)"
RESPONSE=$(df_curl -sf --connect-timeout 5 --max-time 120 -X POST "${BASE}/api/langgraph/runs/wait" \
  -H "Content-Type: application/json" \
  -d '{
    "input": {
      "messages": [{"role": "user", "content": "What are three common causes of slow PostgreSQL queries?"}]
    },
    "config": {}
  }' 2>/dev/null) || RESPONSE=""

ANSWER=$(df_answer <<<"$RESPONSE")
if grep -qiE "postgres|index|query|vacuum|planner" <<<"$ANSWER"; then
  pass "Research request returned relevant results"
  echo "  Answer preview: $(echo "$ANSWER" | head -c 300)"
else
  fail "Research request did not return expected content"
  echo "  Response: $(echo "$RESPONSE" | head -c 300)"
  echo "  Note: This requires OPENROUTER_API_KEY and may take time."
fi

echo ""
echo "DeerFlow Tests: ${PASS} passed, ${FAIL} failed"
if [ "$FAIL" -gt 0 ]; then exit 1; else exit 0; fi
