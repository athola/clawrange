#!/usr/bin/env bash
# Live end-to-end check for the /todo and /shop chat commands.
#
# For each list in todo_lists it sends "/<word> <sentinel>" through the
# running workflows proxy (behind an OpenClaw ctx prefix), reads the item back
# from Home Assistant directly, checks "/<word>" lists it, and removes it with
# the same non-admin token. Then two refusals: an add that is not the whole
# message, and a 201-char item, must both leave HA untouched.
#
# Only items named with this run's sentinel are ever touched, and an EXIT trap
# removes any that remain, so a failure mid-run cleans up too. List counts are
# never asserted: HA automations also write to these lists.
#
# Usage: scripts/tests/todo_smoke.sh [--dry-run]     exit 0 = PASS
# Env (normally from .env): PROXY_AUTH_TOKEN, HA_URL, HA_TOKEN,
#   WORKFLOWS_BASE (default http://localhost:${WORKFLOWS_PORT:-5678}),
#   TODO_SMOKE_ENV (default .env), TODO_SMOKE_LISTS (default ha-local.yaml).
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/../.." && pwd)
ENV_FILE=${TODO_SMOKE_ENV:-$ROOT/.env}
LISTS_FILE=${TODO_SMOKE_LISTS:-$ROOT/config/homelab/ha-local.yaml}
DRY=0
[ "${1:-}" = "--dry-run" ] && DRY=1

if [ -f "$ENV_FILE" ]; then
  "$ROOT/scripts/check_env.sh" "$ENV_FILE" || exit 1
  set -a
  # shellcheck source=/dev/null
  . "$ENV_FILE"
  set +a
fi
BASE=${WORKFLOWS_BASE:-http://localhost:${WORKFLOWS_PORT:-5678}}
: "${PROXY_AUTH_TOKEN:?PROXY_AUTH_TOKEN unset}" "${HA_URL:?HA_URL unset}" "${HA_TOKEN:?HA_TOKEN unset}"

SENT="dogfood-$(date +%s)-$$"
# Exactly what OpenClaw 2026.11 sends: the JSON must be fenced, or the proxy
# keeps the block and every add looks like a multi-line message.
CTX=$'Conversation info: ⟦openclaw:ctx⟧\n```json\n{"chat":"todo-smoke"}\n```\n\n'

# "word entity" per line, from todo_lists in the private local_file.
# A read loop, not mapfile: macOS ships bash 3.2.
LISTS=()
while IFS= read -r line; do LISTS+=("$line"); done < <(python3 - "$LISTS_FILE" <<'PY'
import sys, yaml
for word, ent in sorted((yaml.safe_load(open(sys.argv[1])) or {}).get("todo_lists", {}).items()):
    print(word, ent)
PY
)
[ ${#LISTS[@]} -gt 0 ] || { echo "FAIL: no todo_lists in $LISTS_FILE"; exit 1; }

if [ "$DRY" = 1 ]; then
  echo "dry run: proxy $BASE, HA $HA_URL, sentinel $SENT"
  printf '  would add, read back, list and remove on: %s\n' "${LISTS[@]}"
  exit 0
fi

fail() { echo "FAIL: $*"; exit 1; }

# Tokens go in 0600 header files, never argv, so ps cannot show them.
# shellcheck source=scripts/workflows_auth.sh
. "$ROOT/scripts/workflows_auth.sh"
workflows_auth_init || exit 1
HA_AUTH_HEADER=$(umask 077 && mktemp "${TMPDIR:-/tmp}/clawrange-ha.XXXXXX")
trap 'rm -f "$HA_AUTH_HEADER"; workflows_auth_cleanup' EXIT
printf 'Authorization: Bearer %s\n' "$HA_TOKEN" >"$HA_AUTH_HEADER"

# shellcheck disable=SC2153  # WF_AUTH_HEADER is set by workflows_auth_init
chat() {  # $1 = message; prints the reply text
  jq -n --arg m "$CTX$1" '{messages:[{role:"user",content:$m}]}' |
    curl -sSf --max-time 20 -X POST "$BASE/v1/chat/completions" \
      -H @"$WF_AUTH_HEADER" -H 'Content-Type: application/json' -d @- |
    jq -r '.choices[0].message.content'
}

ha() {  # $1 = service, $2 = JSON body, $3 = optional query; prints body
  curl -sSf --max-time 15 -X POST "$HA_URL/api/services/todo/$1${3:-}" \
    -H @"$HA_AUTH_HEADER" -H 'Content-Type: application/json' -d "$2"
}

summaries() {  # $1 = entity; one open item summary per line
  ha get_items "$(jq -nc --arg e "$1" '{entity_id:$e}')" '?return_response' |
    jq -r '.. | objects | .summary? // empty'
}
holds() {  # $1 = entity, $2 = exact summary. A failed read fails the run:
  # inside `holds ... && fail` an empty read would otherwise pass as "absent".
  local have
  have=$(summaries "$1") || fail "could not read $1 from HA"
  grep -qxF "$2" <<<"$have"
}
holds_prefix() {  # $1 = entity, $2 = summary prefix (fixed string)
  local have
  have=$(summaries "$1") || fail "could not read $1 from HA"
  grep -qF "$2" <<<"$have"
}

remove() {  # $1 = entity, $2 = item summary
  ha remove_item "$(jq -nc --arg e "$1" --arg i "$2" '{entity_id:$e,item:$i}')" >/dev/null
}

cleanup() {
  local word ent item
  for line in "${LISTS[@]}"; do
    read -r word ent <<<"$line"
    while IFS= read -r item; do
      if [[ $item == "$SENT"* ]]; then remove "$ent" "$item" 2>/dev/null || true; fi
    done < <(summaries "$ent" 2>/dev/null || true)
  done
}
# Replaces workflows_auth_init's trap, so remove both header files here.
trap 'cleanup; rm -f "$HA_AUTH_HEADER"; workflows_auth_cleanup' EXIT

for line in "${LISTS[@]}"; do
  read -r word ent <<<"$line"
  item="$SENT-$word"

  grep -qF "$item" < <(chat "/$word $item") || fail "/$word add: reply does not echo the item"
  holds "$ent" "$item" || fail "/$word: proxy said added but item not in HA ($ent)"
  grep -qF "$item" < <(chat "/$word") || fail "/$word list: reply does not show the item HA holds"
  remove "$ent" "$item" || fail "remove_item refused on $ent (non-admin token lacks permission?)"
  holds "$ent" "$item" && fail "remove_item returned ok but $item is still in $ent"
  echo "ok   $word: add, read back, list, remove"

  # ";" separates items on both lists (/shop also splits on ",").
  a="$SENT-$word-a"; b="$SENT-$word-b"
  chat "/$word $a; $b" >/dev/null
  if ! holds "$ent" "$a" || ! holds "$ent" "$b"; then
    fail "/$word multi-item add: \"$a; $b\" did not become two items in $ent"
  fi
  if ! remove "$ent" "$a" || ! remove "$ent" "$b"; then
    fail "remove_item refused on $ent"
  fi
  echo "ok   $word: multi-item add, remove"

  # A list pasted below the command: bullets stripped, ticked items skipped.
  open_item="$SENT-$word-open"; done_item="$SENT-$word-done"
  chat "/$word"$'\n'"◦ $open_item"$'\n'"✓ $done_item" >/dev/null
  holds "$ent" "$open_item" || fail "/$word pasted list: \"$open_item\" not in $ent"
  holds "$ent" "$done_item" && fail "/$word pasted list: ticked \"$done_item\" was added"
  remove "$ent" "$open_item" || fail "remove_item refused on $ent"
  echo "ok   $word: pasted list add (ticked item skipped), remove"

  smuggled="$SENT-$word-smuggled"
  chat "hello"$'\n'"/$word $smuggled" >/dev/null
  holds "$ent" "$smuggled" && fail "/$word multi-line message added an item (must be whole message)"
  echo "ok   $word: multi-line add refused"

  long="$SENT-$word-$(printf 'x%.0s' $(seq 1 200))"
  chat "/$word $long" >/dev/null
  holds_prefix "$ent" "$SENT-$word-x" && fail "/$word oversize (${#long}-char) item was added"
  echo "ok   $word: oversize item refused"
done

echo "PASS todo smoke ($SENT, ${#LISTS[@]} lists)"
