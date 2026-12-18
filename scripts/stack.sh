#!/usr/bin/env bash
# Start/stop the local stack: app Postgres (compose project rag-postgres-openai-python)
# + viewer stack (compose project cxo-demo: collector, Phoenix, Langfuse).
# Usage: scripts/stack.sh up|down|status|logs [service]
# "down" stops containers only; it never removes volumes or the other project.
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
app=(docker compose -f "$root/docker-compose.yaml")
obs=(docker compose -f "$root/observability/compose.yaml" --project-directory "$root/observability" --profile phoenix --profile langfuse)
[ -f "$root/observability/.env" ] || "$root/observability/scripts/init-env.sh" --viewers phoenix,langfuse
case "${1:-}" in
  up)     "${app[@]}" up -d; "${obs[@]}" up -d ;;
  down)   "${obs[@]}" stop; "${app[@]}" stop ;;
  status) "${app[@]}" ps; "${obs[@]}" ps ;;
  logs)   "${obs[@]}" logs --tail 100 "${2:-otel-collector}" ;;
  *) echo "usage: $0 up|down|status|logs [service]" >&2; exit 2 ;;
esac
