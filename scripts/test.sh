#!/bin/sh
# Build the dev image and run every check against throwaway services.
set -eu
cd "$(dirname "$0")/.."

trap 'docker compose -f compose.test.yaml down --volumes >/dev/null 2>&1' EXIT
docker compose -f compose.test.yaml build --quiet tests
docker compose -f compose.test.yaml run --rm tests
