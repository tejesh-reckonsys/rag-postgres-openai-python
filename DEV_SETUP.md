# Local dev setup (Ollama + local Postgres)

Run everything from the repo root.

```shell
# 1. Python env (git-ignored .venv)
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r src/backend/requirements.txt -e src/backend
source .venv/bin/activate

# 2. Config: copy the example and edit (see .env.sample); .env is git-ignored
cp .env.sample .env   # then set OPENAI_CHAT_HOST=ollama, OPENAI_EMBED_HOST=ollama, OLLAMA_* (see below)

# 3. Postgres + pgvector (compose project "rag-postgres-openai-python", host port 5433)
docker compose up -d

# 4. Create schema and seed (101 products, uses the embedding_nomic column already in seed_data.json)
python src/backend/fastapi_app/setup_postgres_database.py
python src/backend/fastapi_app/setup_postgres_seeddata.py

# 5. Frontend build (the backend refuses to start without src/backend/static)
(cd src/frontend && npm install && npm run build)

# 6. Backend
python -m uvicorn fastapi_app:create_app --factory --port 8123
```

Try it:

```shell
curl -s localhost:8123/chat -H 'content-type: application/json' -d '{
  "input":[{"role":"user","content":"Which hiking boots do you have under $150?"}],
  "context":{"overrides":{"top":3,"retrieval_mode":"hybrid","use_advanced_flow":true}}}'
```

## Chat backends (embeddings always use Ollama)

| Setting | Ollama (default) | OpenRouter |
|---|---|---|
| `OPENAI_CHAT_HOST` | `ollama` | `openrouter` |
| endpoint | `OLLAMA_ENDPOINT=http://<ollama-host>:11434/v1` | `OPENROUTER_ENDPOINT=https://openrouter.ai/api/v1` |
| model | `OLLAMA_CHAT_MODEL=gemma4:e4b` | `OPENROUTER_CHAT_MODEL=<a :free model>` |
| key | none | `OPENROUTER_KEY` (only in `.env`) |

Embeddings: `OPENAI_EMBED_HOST=ollama`, `OLLAMA_EMBED_MODEL=nomic-embed-text`, `OLLAMA_EMBEDDING_COLUMN=embedding_nomic`.
Use the Ollama IP, not the MagicDNS hostname (it returns 403).

## Observability (createx-observe, optional)

The library is not in `requirements.txt` (it conflicts with `azure-monitor-opentelemetry`, so the Docker/Azure build is unchanged). Install it into the dev venv:

```shell
CREATEX_OBSERVE_PATH=/home/tejeshkumar/Work/createx/createx-observe scripts/install_observe.sh
```

Settings (in `.env`, see `.env.sample`):

| Variable | Meaning |
|---|---|
| `TELEMETRY_BACKEND` | `createx`, `azure` (legacy Azure Monitor) or `none`; exactly one is active. Default: `createx` if installed |
| `CREATEX_OBSERVE_ENVIRONMENT` | default `demo` |
| `CREATEX_OBSERVE_CAPTURE` | `none` / `redacted` (default) / `full` (local/demo only) |
| `CREATEX_OBSERVE_ENDPOINT` | OTLP/HTTP collector, library default `http://localhost:4318` (port taken on this host: use another) |

Chat requests may carry `context.session_id` and `context.scenario_id` in the body; without them each request is its own session and scenario is `adhoc`.

Conformance checks FT-01 to FT-11 on spans of real requests (needs Ollama and Postgres up; runs the app in-process, no uvicorn):

```shell
python scripts/conformance_check.py              # /chat and /chat/stream, advanced flow, plus FT-08
python scripts/conformance_check.py --flow simple --skip-exporter-down
python scripts/conformance_check.py --tree       # also print the span trees
```

Tests: `TELEMETRY_BACKEND=none` is set in `tests/conftest.py`.

## Viewer stack (collector + Phoenix + Langfuse + Sentry export)

Copied from the library's `deploy/` sample into `observability/` (own compose file, compose project `cxo-demo`). The app's Postgres stays in the root `docker-compose.yaml` (project `rag-postgres-openai-python`); the two files are never merged, so the Postgres container and volume are never touched by the viewer stack.

```shell
scripts/stack.sh up       # Postgres + collector + Phoenix + Langfuse (first run creates observability/.env and .credentials)
scripts/stack.sh status
scripts/stack.sh logs [service]   # default: otel-collector
scripts/stack.sh down     # `stop` only: containers and volumes are kept, other projects untouched
```

| What | Where |
|---|---|
| Collector OTLP/HTTP (the app's `CREATEX_OBSERVE_ENDPOINT`) | http://127.0.0.1:14318 (gRPC 14317); defaults 4317/4318 are taken on this host |
| Phoenix UI | http://127.0.0.1:16006 (default 6006 is taken) |
| Langfuse UI | http://127.0.0.1:3000 |
| Sentry | SaaS, exported by the collector; no local service |
| Logins (Phoenix, Langfuse) | `observability/.credentials` (git-ignored, mode 600; do not print) |
| Secrets, ports, `COLLECTOR_VIEWER_1..3` | `observability/.env` (git-ignored; Sentry endpoint and key live here) |
| Raw evidence of exported spans | `observability/data/traces.jsonl` (git-ignored) |

Sentry values: `SENTRY_OTLP_TRACES_ENDPOINT` must be the full traces URL ending in `/v1/traces`; the project's "OpenTelemetry" client-key endpoint (`.../integration/otlp`) needs that suffix added (otherwise HTTP 404 and dropped spans).

Smoke request:

```shell
curl -s localhost:8123/chat -H 'content-type: application/json' -d '{
  "input":[{"role":"user","content":"Which hiking boots do you have under $150?"}],
  "context":{"session_id":"my-session","scenario_id":"my-scenario","overrides":{"use_advanced_flow":true}}}'
```
