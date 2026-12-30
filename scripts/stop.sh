#!/usr/bin/env bash
# Stop the AI MSP Testbed stack.
# Usage: ./scripts/stop.sh [--all]
#   --all  Also remove compose volumes and orphan containers
#          (docker compose down -v --remove-orphans) for core and DeerFlow.
# Brain/CRM data is bind-mounted under data/ and is never removed here.
set -euo pipefail
cd "$(dirname "$0")/.."

REMOVE_ALL=false
for arg in "$@"; do
  case "$arg" in
    --all) REMOVE_ALL=true ;;
    -h|--help)
      echo "Usage: ./scripts/stop.sh [--all]"
      exit 0
      ;;
    *)
      echo "ERROR: unknown argument: $arg" >&2
      echo "Usage: ./scripts/stop.sh [--all]" >&2
      exit 2
      ;;
  esac
done

FAILED=false

compose_down() {
  # The Claude connector runs from its own overlay file, so a plain
  # `docker compose down` would leave it running on the network it removes.
  if docker inspect msp-connector >/dev/null 2>&1 \
    && docker rm -f msp-connector >/dev/null 2>&1; then
    echo "Removed the Claude connector too. Starting the stack does not bring it"
    echo "  back: run 'make connector-start' after that."
  fi
  if [ "$REMOVE_ALL" = true ]; then
    docker compose down -v --remove-orphans || FAILED=true
  else
    docker compose down || FAILED=true
  fi
}

if [ "$REMOVE_ALL" = true ]; then
  echo "Stopping core stack (OpenClaw + workflows) and removing volumes..."
else
  echo "Stopping core stack (OpenClaw + workflows)..."
fi
compose_down

# Stop DeerFlow if running
if [ -d deer-flow ] && [ -f deer-flow/docker/docker-compose.yaml ]; then
  echo "Stopping DeerFlow..."
  # Upstream deploy.sh started it and exports the paths its compose file
  # interpolates; a bare `docker compose down` fails with "invalid spec".
  (cd deer-flow && ./scripts/deploy.sh down) || FAILED=true
  if [ "$REMOVE_ALL" = true ]; then
    if volumes=$(docker volume ls -q --filter label=com.docker.compose.project=deer-flow); then
      if [ -n "$volumes" ]; then
        # shellcheck disable=SC2086  # one volume name per word
        docker volume rm $volumes >/dev/null || FAILED=true
      fi
    else
      FAILED=true
    fi
  fi
fi

if [ "$FAILED" = true ]; then
  echo "ERROR: could not stop or remove everything (see above); services may still be running." >&2
  exit 1
fi
echo "All services stopped."
