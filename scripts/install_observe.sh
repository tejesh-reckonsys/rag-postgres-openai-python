#!/bin/sh
# Install createx-observe into the active/local venv for the observability demo (see DEV_SETUP.md).
# Usage: CREATEX_OBSERVE_PATH=/path/to/createx-observe scripts/install_observe.sh [path/to/python]
set -eu
cd "$(dirname "$0")/.."
PYTHON="${1:-.venv/bin/python}"
: "${CREATEX_OBSERVE_PATH:?set CREATEX_OBSERVE_PATH to the createx-observe checkout}"

# These come from src/backend/requirements.txt but conflict with createx-observe:
# - azure-monitor-opentelemetry (+ exporter, detectors) pins OpenTelemetry 1.31, the library needs >= 1.46.1
# - opentelemetry-instrumentation-openai is OpenLLMetry (a look-alike of the official GenAI instrumentor):
#   the library warns about it and it would produce duplicate, non-contract spans
# The app code imports them lazily and only with TELEMETRY_BACKEND=azure.
uv pip uninstall --python "$PYTHON" \
  azure-monitor-opentelemetry azure-monitor-opentelemetry-exporter azure-core-tracing-opentelemetry \
  opentelemetry-resource-detector-azure opentelemetry-instrumentation-openai opentelemetry-semantic-conventions-ai \
  opentelemetry-instrumentation-django opentelemetry-instrumentation-flask opentelemetry-instrumentation-psycopg2 \
  opentelemetry-instrumentation-dbapi opentelemetry-instrumentation-wsgi opentelemetry-instrumentation-urllib \
  opentelemetry-instrumentation-urllib3 opentelemetry-instrumentation-requests || true
uv pip install --python "$PYTHON" -r src/backend/requirements-observe.txt
# Brought in by the app's requirements; pinned to the old OpenTelemetry, upgrade to match
uv pip install --python "$PYTHON" -U opentelemetry-instrumentation-aiohttp-client
