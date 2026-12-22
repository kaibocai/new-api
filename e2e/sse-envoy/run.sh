#!/usr/bin/env bash
# Local SSE baseline: build New API from this checkout, bootstrap mock data, measure.
#   ./run.sh          bring up the stack (if needed) and measure
#   ./run.sh down     remove containers, network and volumes of this project only
set -euo pipefail
cd "$(dirname "$0")"
compose=(docker compose -p newapi-sse-e2e -f docker-compose.yml)

if [[ "${1:-}" == "down" ]]; then
  "${compose[@]}" --profile runner down -v --remove-orphans
  exit 0
fi

mkdir -p results
"${compose[@]}" up -d --build --wait new-api postgres redis mock-upstream envoy
if [[ -z "$("${compose[@]}" exec -T postgres psql -U e2e -d newapi -Atc "SELECT 1 FROM tokens WHERE name='sse-e2e'")" ]]; then
  "${compose[@]}" --profile runner run --rm runner python -u runner.py bootstrap
  # Reload channel/option/token caches from the database.
  "${compose[@]}" restart new-api
  "${compose[@]}" up -d --wait new-api
fi
"${compose[@]}" --profile runner run --rm runner python -u runner.py measure
