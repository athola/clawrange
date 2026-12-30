#!/usr/bin/env bash
# Test the OpenClaw layer only.
set -euo pipefail
cd "$(dirname "$0")/../.."

# Source .env for port and token configuration
if [ -f .env ]; then
  ./scripts/check_env.sh .env || exit 1
  set -a
  . ./.env
  set +a
fi

PORT="${OPENCLAW_PORT:-3000}"
BASE="http://localhost:${PORT}"
PASS=0
FAIL=0
SKIP=0

pass() { PASS=$((PASS + 1)); echo "  PASS: $1"; }
fail() { FAIL=$((FAIL + 1)); echo "  FAIL: $1"; }
skip() { SKIP=$((SKIP + 1)); echo "  SKIP: $1"; }

echo "=== OpenClaw Tests ==="

# Test 1: Health check
echo ""
echo "Test 1: Health check"
if curl -sf --connect-timeout 5 --max-time 10 "${BASE}/healthz" >/dev/null 2>&1; then
  pass "OpenClaw is healthy at ${BASE}"
else
  fail "OpenClaw health check failed at ${BASE}"
  echo "  Is the service running? Check: docker compose ps"
  exit 1
fi

# Test 2: Readiness
echo ""
echo "Test 2: Readiness probe"
if curl -sf --connect-timeout 5 --max-time 10 "${BASE}/readyz" >/dev/null 2>&1; then
  pass "OpenClaw is ready"
else
  fail "OpenClaw readiness probe failed"
fi

# Test 3: Send a test message via agent CLI
# Agent id must exist in openclaw/config/openclaw.json (max, max-ops).
# OPENCLAW_TEST_PROMPT / OPENCLAW_TEST_EXPECT override the generic probe.
echo ""
echo "Test 3: Send test message"
AGENT_ID="${OPENCLAW_TEST_AGENT:-max}"
PROMPT="${OPENCLAW_TEST_PROMPT:-Respond with exactly one word: PONG}"
EXPECT="${OPENCLAW_TEST_EXPECT:-PONG}"
ERR_FILE=$(mktemp "${TMPDIR:-/tmp}/clawrange.XXXXXX")
trap 'rm -f "$ERR_FILE"' EXIT
AGENT_RC=0
RESPONSE=$(docker exec msp-openclaw runuser -u node -- openclaw agent --agent "$AGENT_ID" \
  -m "$PROMPT" --json 2>"$ERR_FILE") || AGENT_RC=$?

AGENT_TEXT=$(echo "$RESPONSE" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('result',{}).get('payloads',[{}])[0].get('text',''))" 2>/dev/null) || AGENT_TEXT=""

if grep -qiE "$EXPECT" <<<"$AGENT_TEXT"; then
  pass "Got expected response (${EXPECT})"
  echo "  Response: $(echo "$AGENT_TEXT" | head -c 200)"
elif grep -qi "billing\|credits\|balance\|insufficient" <<<"$AGENT_TEXT"; then
  skip "The agent answers, but no model did (OpenRouter balance empty)"
  echo "  Top up at: https://openrouter.ai/settings/credits"
else
  fail "Response did not match: ${EXPECT}"
  echo "  Response: $(echo "$AGENT_TEXT" | head -c 300)"
  if [ "$AGENT_RC" -ne 0 ] || [ -s "$ERR_FILE" ]; then
    echo "  openclaw agent exit code: ${AGENT_RC}"
    echo "  stderr:"
    head -c 1000 "$ERR_FILE" | sed 's/^/    /'
  fi
  echo "  Note: This may fail if OPENROUTER_API_KEY is not set."
fi

echo ""
echo "OpenClaw Tests: ${PASS} passed, ${FAIL} failed, ${SKIP} skipped"
if [ "$FAIL" -gt 0 ]; then exit 1; else exit 0; fi
