# shellcheck shell=bash
# Sourced (not executed) by the test scripts that call DeerFlow's gateway.
#
# The gateway rejects anonymous /api calls. Upstream deploy.sh writes an
# internal service token into the clone; send it via curl -K on stdin so the
# token never appears in argv (ps). POSTs also need the CSRF double-submit
# pair: the same random value as cookie and header.
DF_TOKEN_FILE="deer-flow/backend/.deer-flow/.internal-auth-token"

df_curl() {
  if [ -r "$DF_TOKEN_FILE" ]; then
    df_csrf=$(openssl rand -hex 16)
    printf 'header = "X-DeerFlow-Internal-Token: %s"\nheader = "X-CSRF-Token: %s"\ncookie = "csrf_token=%s"\n' \
      "$(cat "$DF_TOKEN_FILE")" "$df_csrf" "$df_csrf" | curl -K - "$@"
  else
    curl "$@"
  fi
}

# Print the text of the last AI message in a /runs/wait reply on stdin, or
# nothing. The reply repeats the question, so a check on the whole body
# passes on the question's own words.
df_answer() {
  python3 -c '
import json, sys

try:
    messages = json.load(sys.stdin)["messages"]
    last = [m for m in messages if m.get("type") == "ai"][-1]["content"]
except (ValueError, KeyError, IndexError, TypeError, AttributeError):
    sys.exit(0)
if isinstance(last, list):
    last = " ".join(b.get("text", "") for b in last if isinstance(b, dict))
print(last)
'
}
