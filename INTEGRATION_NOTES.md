# Integration notes (createx-observe into rag-postgres-openai-python)

## Library findings

| id | stage | kind | what happened | workaround | suggested library fix |
|---|---|---|---|---|---|
| (none yet) | 0 | | | | |

### Redaction gaps

(none yet)

## Docs gaps

(none yet)

## Viewer findings

- Phoenix: (not yet)
- Langfuse: (not yet)
- Sentry: (not yet)

## Setup notes

Stage 0 (baseline, no observability):

- Ollama: requests to the Ollama machine by hostname returned HTTP 403 (Ollama Host-header check). Use the machine's IP address in `OLLAMA_ENDPOINT` (`http://<ollama-ip>:11434/v1`).
- Postgres: new root `docker-compose.yaml` (project name `rag-postgres-openai-python`, pgvector/pgvector:pg16). Host port 5432 is taken, so it is published on 127.0.0.1:5433; `.env` uses `POSTGRES_HOST=localhost:5433` (the port rides along in the SQLAlchemy URL). 101 items seeded; `embedding_nomic` comes from `seed_data.json`, no re-embedding.
- The backend fails at startup unless the frontend is built (`src/backend/static/assets` is mounted); run `npm install && npm run build` in `src/frontend`.
- OpenRouter: the app had no generic OpenAI-compatible chat path, so `OPENAI_CHAT_HOST=openrouter` was added (`openai_clients.py`, `dependencies.py`) with `OPENROUTER_ENDPOINT`, `OPENROUTER_KEY`, `OPENROUTER_CHAT_MODEL`. Not exercised yet (no key). Note the app talks to the Responses API (`/v1/responses`, via openai-agents `OpenAIResponsesModel`); Ollama serves this, OpenRouter's Responses endpoint is beta, so it may need checking when a key exists.
- gemma4:e4b tool-calling quirk: the query-rewrite step is a function tool (`search_database`, `stop_on_first_tool`). Gemma often sends a placeholder string (`""`, `"any"`, `"All Brands"`) for unused optional `brand_filter`/`price_filter` instead of omitting them. Pydantic validation then fails, the SDK returns an error string as the tool output, and `/chat` returns `'str' object has no attribute 'query'` (about 50% of requests). Fix in `rag_advanced.py`: the tool accepts `Union[Filter, str]` and treats a string as no filter. (A `BeforeValidator` annotation was ignored by the SDK's schema handling.) This slightly widens the tool JSON schema.
- Response latency with gemma4:e4b: roughly 4-15 s per `/chat`.
- Existing telemetry in the app (for stage 1): `fastapi_app/__init__.py` enables `azure-monitor-opentelemetry` (`configure_azure_monitor`), `OpenAIInstrumentor` (opentelemetry-instrumentation-openai) and `SQLAlchemyInstrumentor`, only when `APPLICATIONINSIGHTS_CONNECTION_STRING` is set; `rag_advanced.py` calls `set_tracing_disabled(True)` for the openai-agents SDK. All left untouched, inactive in this env.
- Dev commands: see `DEV_SETUP.md`.
