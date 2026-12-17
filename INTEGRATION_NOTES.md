# Integration notes (createx-observe into rag-postgres-openai-python)

## Library findings

| id | stage | kind | what happened | workaround | suggested library fix |
|---|---|---|---|---|---|
| F-01 | 1 | friction | `createx-observe` needs OpenTelemetry >= 1.46.1; `azure-monitor-opentelemetry` (already in the app) pins 1.31. Both cannot be installed together. The OpenLLMetry package (`opentelemetry-instrumentation-openai`) is a look-alike the library warns about and would duplicate spans. | Library is an optional install (`scripts/install_observe.sh`) that removes the Azure Monitor / OpenLLMetry packages from the dev venv; app imports of those are lazy and only used with `TELEMETRY_BACKEND=azure`. `requirements.txt` untouched so the Docker/Azure build is unchanged. | Document the conflict; relax or test the OTel pin range. |
| F-02 | 1 | missing feature | `init()` / `instrument=` cannot pass options to instrumentors (for example `exclude_spans` for the ASGI middleware). A streamed answer produced about 173 spans (one per `http.response.body` message) and an `http receive` span as long as the stream. | `OTEL_PYTHON_ASGI_EXCLUDE_SPANS=send,receive`, set with `setdefault` in `setup_observability()`. | Exclude ASGI send/receive spans by default or expose instrumentor kwargs. |
| F-03 | 1 | friction | `instrument="auto"` enables httpx. Its client spans duplicate the LLM and embedding spans (same call, no content, plus a URL). | Explicit `instrument=["openai", "fastapi"]`. | Do not enable httpx in `auto` when the openai instrumentor is active, or document it. |
| F-04 | 1 | doc gap | SQLAlchemy instrumentation is not part of the library; `SQLAlchemyInstrumentor` is a process-wide singleton and ignores a second `instrument()` ("already instrumented"). A second app in one process (tests, conformance script) got no SQL spans. | App instruments the engine itself with the library's tracer provider and calls `uninstrument()` on shutdown. | Document, or offer `instrument=["sqlalchemy"]` with correct re-init. |
| F-05 | 1 | friction | Error category is only classified on LLM-kind spans. A failing LLM call gives `provider_error` on the LLM span but `unknown` on the parent AGENT span, and the HTTP root stays OK when the app swallows the exception and returns 200. | App calls `cx.record_error(category, exc)` on the root span (`record_request_error`) with its own exception to category map. | Propagate the category from a failed child span, or let `step` classify provider exceptions on any kind. |
| F-06 | 1 | friction | Default OTLP endpoint `http://localhost:4318` collides with another service on this host (spans would go to a foreign collector). | `.env` sets `CREATEX_OBSERVE_ENDPOINT=http://127.0.0.1:14318` (closed port, placeholder until Stage 2). | None needed; mention in docs that the default is the standard OTLP port. |
| F-07 | 1 | friction | FastAPI helper plus the class-level FastAPI instrumentor patch warns about double instrumentation when an app is created again in one process (re-init). | Harmless; app creation is once per process in production. | Make `instrument(app)` quiet when already patched. |
| F-08 | 1 | friction | SQL spans (from the SQLAlchemy instrumentor) are named only `SELECT` / `WITH` / `connect`. | Kept as children of the retrieval step. | None (instrumentor behaviour). |
| F-09 | 1 | doc gap | FT-06 (redaction) can only pass if redaction tokens appear in captured content, so a canary must travel through the app and the capture mode must be `redacted`. FT-08 is not computed by `run_checks` unless `exporter_down=` is passed. | `scripts/conformance_check.py` puts the canary into the user message and runs `check_exporter_down` once. | State both in the integration guide. |
| F-10 | 1 | friction | `full` capture is refused unless environment is `local`/`demo`. | App defaults to `demo` + `redacted`. | None (intended); mention in the guide's quick start. |

### Redaction gaps

- In `none` mode free attributes such as `db.statement` only get secret redaction, not PII redaction (SQL text is exported as is). In `redacted` mode the SQL parameters are not in `db.statement` here, but the SQL text of the hybrid search (with the embedding vector literal inlined by the driver for display) is exported; not a PII issue, but large.
- Only content attributes (`input.value`, `output.value`, `llm.*` messages, retrieval documents) go through the redactor. App-defined attributes (`app.retrieval.filters`, tool arguments) are free-form: a filter value would be exported unredacted if it held PII.
- (to extend in later stages)

## Docs gaps

Learned from the library code, not from the docs:

- Span kind attribute is `openinference.span.kind` (`contract.SPAN_KIND`), not `createx.span.kind`.
- `OTEL_PYTHON_ASGI_EXCLUDE_SPANS` is the only way to drop ASGI send/receive spans; the guide never says the FastAPI helper generates them.
- `init()` is idempotent and never raises; arguments fall back to `CREATEX_OBSERVE_*` variables; `OTEL_EXPORTER_OTLP_*` is also honoured.
- The OpenLLMetry instrumentor is a look-alike (duplicate spans) and conflicts with azure-monitor's OTel pin.
- The official OpenAI instrumentor covers chat, embeddings and the Responses API, which is what openai-agents uses; the agents SDK model calls appear as LLM spans without extra work.
- `cx.step` works as sync/async context manager and as a decorator on (async) generators; the decorator is how a streamed answer stays inside one step.
- `capture_spans(install, shutdown)` hands `install` the exporter to pass to `init(exporter=...)`.

## Instrumentation decisions

Code: `src/backend/fastapi_app/observability.py` (the only place that touches the library) plus small step wrappers in the RAG modules.

Own step or span:

| Unit of work | Span | Why |
|---|---|---|
| HTTP request (`/chat`, `/chat/stream`) | server span from the FastAPI helper = root | carries session/scenario context, `input.value`/`output.value`, error status |
| Query rewrite (advanced flow) | AGENT `Searcher`, `app.rag.stage=query_rewrite` | a model decision with its own LLM call and tool call |
| `search_database` tool | TOOL | arguments and result summary (id, name, price) |
| Hybrid search | RETRIEVER `postgres_items` | documents with id, RRF score, content; empty results recorded with `record_empty_retrieval` |
| Query embedding | EMBEDDING (OpenAI instrumentor) | automatic |
| Answer generation | AGENT `Answerer`, `app.rag.stage=answer_generation`; for streaming a decorated async generator | one step also for streamed output |
| Each model call | LLM (OpenAI instrumentor) | automatic |
| SQL statements | SQLAlchemy spans, children of the retrieval step | kept: cheap, show which query is slow |

Context: the client sends `context.session_id` and `context.scenario_id` in the chat request body (the library reads no headers). Defaults: a new `session-<uuid>` per request and scenario `adhoc`. `run_id` is a fresh uuid per request, shared by the handler and the stream generator; `workflow_name` is `rag_advanced` or `rag_simple`; `feature` is `chat` or `chat_stream`.

Not instrumented (deliberate): httpx client spans (duplicates), ASGI send/receive, prompt building, pydantic validation, the N+1 item fetch loop (visible through the SQL spans), `/items`, `/similar`, `/search` endpoints (server and SQL spans only), the frontend (it does not send a `session_id`; follow-up). No wrapper chain step: the HTTP server span is the root.

Existing tracing:

- Azure Monitor, `OpenAIInstrumentor` (OpenLLMetry) and the app's `SQLAlchemyInstrumentor` setup now run only with `TELEMETRY_BACKEND=azure` (the default only when the library is not installed and `APPLICATIONINSIGHTS_CONNECTION_STRING` is set). Exactly one backend is active, so no duplicate spans and nothing reaches Application Insights while createx is active.
- openai-agents tracing stays disabled (`set_tracing_disabled(True)`), so nothing is sent to OpenAI; the model calls are traced by the OpenAI instrumentor.
- The OTLP endpoint comes from `CREATEX_OBSERVE_ENDPOINT` (or `OTEL_EXPORTER_OTLP_*`); the library default is `localhost:4318`.

Not wired: Azure/azd infra variables (`infra/`, workflow); this is a local demo only. The OpenRouter chat path is untested with the library.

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

Stage 1 (library integration):

- Install: `CREATEX_OBSERVE_PATH=/path/to/createx-observe scripts/install_observe.sh` (adds `src/backend/requirements-observe.txt`, removes the conflicting Azure Monitor / OpenLLMetry packages from the venv). `pip check` in that venv reports the app's own requirements as unmet; expected.
- Host port 4318 (default OTLP) is taken by another service, so `.env` points the endpoint at the closed port `127.0.0.1:14318` until the collector exists (spans are dropped without errors; FT-08 verifies this).
- Unit tests that need Postgres (`tests/test_api_routes.py`, `tests/test_postgres_searcher.py`) use `localhost:5432`, which is another service on this host; they were not run. `tests/test_observability.py` and the DB-free tests were.
- Conformance: `python scripts/conformance_check.py` (see `DEV_SETUP.md`). Last run: FT-01 to FT-11 pass for `/chat` and `/chat/stream`, advanced flow (13 spans each); simple flow passes FT-01..07, 09..11.
