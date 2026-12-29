#!/usr/bin/env bash
# Grant OpenClaw read access to single files from the owner's home (TR-024).
#
# OpenClaw cannot see the home directory. A grant copies one file into
# data/openclaw-grants, which is mounted read-only as granted/ in both agent
# workspaces, and lists it in granted/INDEX.md. The copy is a snapshot:
# grant again to refresh it. Granting happens only here, on the laptop, so a
# chat message can never widen what the bot can read.
#
#   scripts/grant.sh grant <path>    NAME=<name> to rename, FORCE=1 for secrets
#   scripts/grant.sh list
#   scripts/grant.sh revoke <name>   ALL=1 with no name revokes everything
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GRANTS_DIR="${GRANTS_DIR:-$ROOT/data/openclaw-grants}"
META="$GRANTS_DIR/.meta"
MAX_BYTES=$((2 * 1024 * 1024))
NAME_RE='^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$'

die() { echo "grant: $*" >&2; exit 1; }

# Follow symlinks by hand: macOS has no `realpath -e`. Fails on a loop, a
# dangling link or a missing directory.
resolve() {  # $1 = path; prints the physical absolute path
  local path="$1" dir target hops=0
  while [ -L "$path" ]; do
    hops=$((hops + 1))
    [ "$hops" -le 40 ] || return 1
    target="$(readlink -- "$path")" || return 1
    case "$target" in
      /*) path="$target" ;;
      *) path="$(dirname -- "$path")/$target" ;;
    esac
  done
  dir="$(cd -P -- "$(dirname -- "$path")" 2>/dev/null && pwd -P)" || return 1
  printf '%s/%s\n' "${dir%/}" "$(basename -- "$path")"
}

# The bot's own data/ or config/, in a checkout of any name or place.
in_bot_state() {  # $1 = resolved absolute path
  local dir="${1%/*}" child=""
  while [ -n "$dir" ]; do
    if [ -f "$dir/workflows/llm_proxy.py" ] || [ -f "$dir/openclaw/sync-heartbeat.sh" ]; then
      case "$child" in data | config) return 0 ;; esac
    fi
    child="${dir##*/}"
    dir="${dir%/*}"
  done
  return 1
}

# Paths that hold credentials or the bot's own state. Matched on the
# resolved path, so a harmless-looking symlink to one is refused too, and
# in lower case: macOS file systems ignore case.
secret_reason() {  # $1 = resolved path relative to $HOME
  local lower base
  lower="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
  base="${lower##*/}"
  case "/$lower/" in
    */.ssh/* | */.gnupg/* | */.aws/* | */.azure/* | */.kube/* | */.docker/* \
      | */.claude/* | */.config/gh/* | */.password-store/* | */.local/share/keyrings/* \
      | */.config/gcloud/* | */.config/rclone/* | */.config/op/* | */.terraform.d/* \
      | */.openclaw/* | */.git/* | */.m2/* | */.config/doctl/* | */.config/hub/* \
      | */.local/share/kwalletd/* | */.electrum/* | */.bitcoin/* \
      | */.codex/* | */.gemini/* | */.mozilla/* | */.config/google-chrome/* | */.config/chromium/* \
      | /clawrange/data/* | /clawrange/config/*)
      echo "it is under a credential or bot-state directory"; return ;;
  esac
  case "$base" in
    .env* | *.env | *.env.* | *.env~ | *.pem | *.key | *.p8 | *.p12 | *.pfx | *.jks | *.keystore \
      | *.kdbx | *.ppk | *.ovpn | *.gpg | *.asc | id_rsa* | id_dsa* | id_ecdsa* \
      | id_ed25519* | .netrc | _netrc | .pgpass | .my.cnf | .npmrc | .pypirc \
      | .git-credentials | known_hosts | rclone.conf | *_history \
      | .claude.json* | auth.json | .s3cfg | .boto | .dockercfg | *kubeconfig* \
      | .authinfo | wallet.dat | *.wallet | *.tfstate | *.tfstate.* | *.tfvars)
      echo "its name marks it as a secret"; return ;;
  esac
  case "$lower" in
    *token* | *secret* | *password* | *passwd* | *credential* | *apikey* | *api_key*)
      echo "its path mentions a secret"; return ;;
  esac
}

# $1 = grant name. Refuses the names reindex writes, in any case: macOS file
# systems ignore case, so a file granted as index.md would become the index.
valid_name() {
  [[ $1 =~ $NAME_RE ]] || return 1
  case "$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')" in
    index.md | index.md.tmp) return 1 ;;
  esac
}

reindex() {
  mkdir -p "$META"
  {
    echo "# Files the owner granted"
    echo
    echo "Read-only snapshots. To get another file, ask the owner to run"
    echo "\`make grant P=<path>\` on their laptop."
    echo
    echo "| file | copied from | granted (UTC) |"
    echo "|---|---|---|"
    local m
    for m in "$META"/*; do
      [ -f "$m" ] || continue
      # A | in the path would start another column.
      printf '| %s | %s | %s |\n' "${m##*/}" "$(sed -n '1s/|/\\|/g;1p' "$m")" "$(sed -n 2p "$m")"
    done
  } >"$GRANTS_DIR/INDEX.md.tmp"
  mv "$GRANTS_DIR/INDEX.md.tmp" "$GRANTS_DIR/INDEX.md"
}

cmd_grant() {
  local src="${1:-}"
  [ -n "$src" ] || die "usage: grant <path>"
  # The record and the index hold one path per line, and the bot reads both.
  local plain="has a line break or another control character in its path; rename it first"
  case "$src" in *[[:cntrl:]]*) die "the file $plain" ;; esac
  [ -e "$src" ] || die "$src does not exist"
  local real home rel name why
  real="$(resolve "$src")" || die "cannot resolve $src"
  case "$real" in *[[:cntrl:]]*) die "the file $plain" ;; esac
  home="$(cd -P -- "$HOME" && pwd -P)"
  [ -f "$real" ] || die "$src is not a regular file (grant files one at a time)"
  case "$real" in
    "$home"/*) rel="${real#"$home"/}" ;;
    *) die "$src resolves outside your home directory ($real)" ;;
  esac
  local label  # how the source is shown: ~/<path>, a label, not a path
  printf -v label '%s/%s' '~' "$rel"
  why="$(secret_reason "$rel")"
  if [ -z "$why" ] && in_bot_state "$real"; then
    why="it is under a credential or bot-state directory"
  fi
  if [ -n "$why" ] && [ "${FORCE:-}" != 1 ]; then
    die "refusing $label: $why. Re-run with FORCE=1 if you are sure."
  fi
  [ "$(wc -c <"$real")" -le "$MAX_BYTES" ] || die "$label is over 2 MB"

  name="${NAME:-${real##*/}}"
  valid_name "$name" || die "bad name '$name' (use NAME=)"
  mkdir -p "$META"
  if [ -f "$META/$name" ] && [ "$(sed -n 1p "$META/$name")" != "$label" ]; then
    die "$name is already granted from $(sed -n 1p "$META/$name"); pick another with NAME="
  fi
  install -m 0644 -- "$real" "$GRANTS_DIR/$name"
  printf '%s\n%s\n' "$label" "$(date -u +%Y-%m-%dT%H:%MZ)" >"$META/$name"
  reindex
  echo "granted $label as granted/$name"
}

cmd_revoke() {
  local name="${1:-}"
  if [ -z "$name" ] && [ "${ALL:-}" = 1 ]; then
    rm -f -- "${GRANTS_DIR:?}"/* "${META:?}"/* 2>/dev/null || true
    reindex
    echo "revoked every grant"
    return
  fi
  valid_name "$name" || die "bad name '$name'"
  [ -f "$META/$name" ] || die "$name is not granted (see: make grants)"
  rm -f -- "$GRANTS_DIR/$name" "$META/$name"
  reindex
  echo "revoked $name"
}

case "${1:-}" in
  grant) shift; cmd_grant "$@" ;;
  revoke) shift; cmd_revoke "$@" ;;
  list)
    if [ -f "$GRANTS_DIR/INDEX.md" ]; then cat "$GRANTS_DIR/INDEX.md"; else echo "nothing granted"; fi
    ;;
  *) die "usage: grant.sh grant <path> | list | revoke <name>" ;;
esac
