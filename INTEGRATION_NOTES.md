# Integration notes (createx-observe into rag-postgres-openai-python)

## Library findings

| id | stage | kind | what happened | workaround | suggested library fix |
|---|---|---|---|---|---|
| F-01 | 1 | friction | `createx-observe` needs OpenTelemetry >= 1.46.1; `azure-monitor-opentelemetry` (already in the app) pins 1.31. Both cannot be installed together. The OpenLLMetry package (`opentelemetry-instrumentation-openai`) is a look-alike the library warns about and would duplicate spans. | Library is an optional install (`scripts/install_observe.sh`) that removes the Azure Monitor / OpenLLMetry packages from the dev venv; app imports of those are lazy and only used with `TELEMETRY_BACKEND=azure`. `requirements.txt` untouched so the Docker/Azure build is unchanged. | Document the conflict; relax or test the OTel pin range. |
| F-02 | 1 | missing feature | `init()` / `instrument=` cannot pass options to instrumentors (for example `exclude_spans` for the ASGI middleware). A streamed answer produced about 173 spans (one per `http.response.body` message) and an `http receive` span as long as the stream. | `OTEL_PYTHON_ASGI_EXCLUDE_SPANS=send,receive`, set with `setdefault` in `setup_observability()`. | Exclude ASGI send/receive spans by default or expose instrumentor kwargs. | **Now covered by the library:** `integrations.fastapi.instrument(app)` / `init` exclude ASGI send/receive spans by default; the demo's `OTEL_PYTHON_ASGI_EXCLUDE_SPANS` workaround was removed.
| F-03 | 1 | friction | `instrument="auto"` enables httpx. Its client spans duplicate the LLM and embedding spans (same call, no content, plus a URL). | Explicit `instrument=["openai", "fastapi"]`. | Do not enable httpx in `auto` when the openai instrumentor is active, or document it. | **Now covered by the library:** `auto` skips httpx itself. The demo keeps the explicit `INSTRUMENT = ["openai", "fastapi"]` so it picks up no other instrumentors.
| F-04 | 1 | doc gap | SQLAlchemy instrumentation is not part of the library; `SQLAlchemyInstrumentor` is a process-wide singleton and ignores a second `instrument()` ("already instrumented"). A second app in one process (tests, conformance script) got no SQL spans. | App instruments the engine itself with the library's tracer provider and calls `uninstrument()` on shutdown. | Document, or offer `instrument=["sqlalchemy"]` with correct re-init. | **Now covered by the library:** `integrations.sqlalchemy.instrument_engine(engine)` (extra `[sqlalchemy]`, handles the singleton and re-init) and `shutdown()` undoes it; the demo's own `SQLAlchemyInstrumentor` calls were removed.
| F-05 | 1 | friction | Error category is only classified on LLM-kind spans. A failing LLM call gives `provider_error` on the LLM span but `unknown` on the parent AGENT span, and the HTTP root stays OK when the app swallows the exception and returns 200. | App calls `cx.record_error(category, exc)` on the root span (`record_request_error`) with its own exception to category map. | Propagate the category from a failed child span, or let `step` classify provider exceptions on any kind. |
| F-06 | 1 | friction | Default OTLP endpoint `http://localhost:4318` collides with another service on this host (spans would go to a foreign collector). | `.env` sets `CREATEX_OBSERVE_ENDPOINT=http://127.0.0.1:14318` (closed port, placeholder until Stage 2). | None needed; mention in docs that the default is the standard OTLP port. |
| F-07 | 1 | friction | FastAPI helper plus the class-level FastAPI instrumentor patch warns about double instrumentation when an app is created again in one process (re-init). | Harmless; app creation is once per process in production. | Make `instrument(app)` quiet when already patched. |
| F-08 | 1 | friction | SQL spans (from the SQLAlchemy instrumentor) are named only `SELECT` / `WITH` / `connect`. | Kept as children of the retrieval step. | None (instrumentor behaviour). |
| F-09 | 1 | doc gap | FT-06 (redaction) can only pass if redaction tokens appear in captured content, so a canary must travel through the app and the capture mode must be `redacted`. FT-08 is not computed by `run_checks` unless `exporter_down=` is passed. | `scripts/conformance_check.py` puts the canary into the user message and runs `check_exporter_down` once. | State both in the integration guide. |
| F-10 | 1 | friction | `full` capture is refused unless environment is `local`/`demo`. | App defaults to `demo` + `redacted`. | None (intended); mention in the guide's quick start. |
| F-11 | 2 | doc gap / bug | Sentry fragment uses `traces_endpoint: ${env:SENTRY_OTLP_TRACES_ENDPOINT}` verbatim. The Sentry client-key page gives `.../integration/otlp` (no `/v1/traces`); using that value gives HTTP 404 from Sentry and the collector logs "Exporting failed. Dropping data" (a permanent error, nothing retried). | `.env` value ends in `/v1/traces`. | State in `.env.example` and `deploy/README.md` that the value must end in `/v1/traces`, or have the fragment use `endpoint:` (which appends it). |
| F-12 | 2 | friction | `deploy/` is designed to be merged into one compose file. That gives one project name; the task needs the app Postgres and the viewer stack in different projects. | Kept two compose files: root `docker-compose.yaml` (project `rag-postgres-openai-python`, untouched) and `observability/compose.yaml` (`name: cxo-demo`, copied as is plus that line). `scripts/stack.sh` runs both. | Document the "separate compose project" layout as an option; the sample has no `name:`, so the project is named after the directory. |
| F-13 | 2 | friction | `init-env.sh --viewers` takes only the viewers it knows; Sentry in a slot works but the script's closing hint says Sentry is manual. `COLLECTOR_UID/GID` was set to 1002 (ours) correctly. Collector 0.167 warns on every start: `otlphttp` alias and `batch` processor deprecated. | None needed. | Move to `otlp_http` and exporter-level batching. |
| F-14 | 2 | friction | Default host ports 4317/4318/6006 are taken here; the stack needs `OTLP_*_PORT`/`PHOENIX_PORT` overrides. They are supported through `.env`. | `.env`: 14317, 14318, 16006. | None. |
| F-15 | 3a | missing feature | `init(exporter=...)` replaces the OTLP exporter, so conformance capture and export to the collector cannot happen together. | `Tee(SpanExporter)` forwarding to `InMemoryCapture` and an `OTLPSpanExporter`, passed as `exporter=` (verified: traces reached the collector). | An "also capture" option, or a ready `tee` exporter in `conformance`. | **Now covered by the library:** `init(also_export_to=...)` (this demo's conformance script never needed its own tee: it passes the in-memory capture as `exporter=`).
| F-16 | 3a/3b | bug / friction | A failing RETRIEVER step span (DB down, statement timeout) fails FT-07: `createx.retrieval.top_k` and `result_count` are required but only `set_retrieval` (after success) writes them. | 3b: `top_k` (known from the request) and `data_source` are now set when the step starts; `result_count` is not faked, so S18 and S20 failed FT-07 for exactly that attribute and were listed as `known-gap F-16`. **Fixed in the library (verified live 2026-12-18):** a failed RETRIEVER no longer needs `result_count`; S18 and S20 pass and the allowance is removed. | Do not require `result_count` on an ERROR span, or let `step("retrieval")` take `top_k` up front. |
| F-17 | 3a | missing feature | A 422 (request validation, handler never runs) gives a root span with no `run.id`/`session.id`/`scenario.id`, status UNSET and no content: FT-02 and FT-06 fail, outcome `error` cannot be expressed, and the trace cannot be tied to its scenario. | Runner uses only the checks that apply (trace shape, forbidden kinds, status code). | Client-error expectation (`outcome="client_error"`), and FT-02/06 should skip spans without GenAI content. | 3b: the app now reads optional `X-Session-Id` / `X-Scenario-Id` headers (`HeaderContextMiddleware`), so the 422 trace has session and scenario and FT-02 passes; FT-06 (no content on a request that never reached the handler) stays a `known-gap F-17` in S21. Library fix: a header-to-context helper, and a client-error outcome (`outcome="client_error"`, no FT-06 content rule). **Now covered by the library:** `integrations.fastapi.add_header_context(app)` replaces the demo's `HeaderContextMiddleware`, and S21 uses `outcome="client_error"`. **Fixed:** FT-06 now exempts a rejected request (4xx root, no step spans); S21 passes with no allowance.
| F-18 | 3a | friction | No latency/slowness in `Expectation` or the contract; slow runs are `ok`. | Runner extras (`latency_share`, baseline compare). | Optional `max_duration` / `slow` expectation. |
| F-19 | 3a | friction | Errors swallowed by the agents SDK inside a tool (embedding or DB failure) end as a misleading root error (`AttributeError: 'str' object has no attribute 'query'`, category `unknown`); the library classifies only the leaf (LLM/SQL spans). Nothing marks "root cause span". | Runner `root_cause` extra: deepest ERROR span. | Propagate the leaf's category to ancestors, or an `error.root_cause` marker. |
| F-20 | 3a | friction | SDK-internal retries (openai client `max_retries=2`) are one long LLM span with no `createx.retry` event; the FT-11 recovery rule cannot be shown for this app. | Documented as not demonstrable. | Instrumentor could emit retry events. |
| F-21 | 3b | doc gap | `cx.record_fallback(from_, to, reason)` only accepts an error category as `reason` (found in code); the guide shows a free text. | `reason="tool_schema_error"` for the placeholder-filter coercion (S05; the coercion was later removed, so nothing calls it now). | Say so in the guide, or accept free text in a separate attribute. |
| F-22 | 3b | doc gap | `run_checks` never computes FT-08 (exporter down) or FT-12 (sessions); the guide documents all twelve. FT-12 is `check_session(runs, session_id)`, FT-08 is `check_exporter_down(...)`. | Runner calls both explicitly (S09 uses `check_session`; FT-08 is in `scripts/conformance_check.py`). | One sentence in the conformance guide. |
| F-23 | 3b | friction | FT-06 in `redacted` mode fails for any run that has no redaction token in content, so every scenario (even a model-behaviour one) must carry a canary in the question; runs that fail before content is captured cannot pass FT-06 (S21). | Canary text appended to every question; S21 is a `known-gap F-17`. | Only require tokens when the scenario says it put sensitive text in. |
| F-24 | 3b | friction | `Fault(span_kind=..., error_category=...)` matches any ERROR span with that kind; it does not say "the root cause is this span". A trace whose deepest error is the EMBEDDING span but whose root says `AttributeError` passes FT-09 either way. | `demo/checks.py::root_cause` (deepest ERROR span must match) for every error scenario. | A `root_cause` expectation, or a `deepest_error` helper in `conformance`. |
| F-25 | 3b | friction | Streamed answers: the Answerer step must be a decorated async generator to stay open for the whole stream; the HTTP root span ends with the response. Nothing in the contract says a GenAI span may end after its server parent. | Ordering check in the runner (S02, S03). | Document it. |

### Redaction gaps

- In `none` mode free attributes such as `db.statement` only get secret redaction, not PII redaction (SQL text is exported as is). In `redacted` mode the SQL parameters are not in `db.statement` here, but the SQL text of the hybrid search (with the embedding vector literal inlined by the driver for display) is exported; not a PII issue, but large.
- Only content attributes (`input.value`, `output.value`, `llm.*` messages, retrieval documents) go through the redactor. App-defined attributes (`app.retrieval.filters`, tool arguments) are free-form: a filter value would be exported unredacted if it held PII.
- Verified in 3b (S20, real `statement_timeout`): the exception event of the failed SQL statement (and of the retrieval and HTTP spans above it) is redacted and truncated by the library (`exception.message` is cut after about 2 000 characters with a `...[N chars]` marker, `exception.stacktrace` after 4 000). The raw canary question and the 768-value embedding vector are not on any span; they sit after the cut. `db.statement` holds the SQL with `$n` placeholders only. The full parameters do appear in the app's own error log (`logging.exception` in the handler), which is outside telemetry. A shorter failing statement would put its (redacted) parameters inside the cut, so this depends on statement length, not on a rule. S10 and S11 scan every string of every span (names, attributes, event attributes, status descriptions) for the canary values: none found in `redacted` or `none` mode.
- `createx.error.category` is classified from the exception type; a cancelled SQL statement is `timeout` (good), but the SQL span's `error.type` is `_OTHER` instead of the driver's class because the SQLAlchemy instrumentor sets it (instrumentor behaviour, not the library).
- (to extend in later stages)

## Docs gaps

Learned from the library code, not from the docs:

- Span kind attribute is `openinference.span.kind` (`contract.SPAN_KIND`), not `createx.span.kind`.
- `OTEL_PYTHON_ASGI_EXCLUDE_SPANS` is the only way to drop ASGI send/receive spans; the guide never says the FastAPI helper generates them. (Now the library excludes them by default, see F-02.)
- `init()` is idempotent and never raises; arguments fall back to `CREATEX_OBSERVE_*` variables; `OTEL_EXPORTER_OTLP_*` is also honoured.
- The OpenLLMetry instrumentor is a look-alike (duplicate spans) and conflicts with azure-monitor's OTel pin.
- The official OpenAI instrumentor covers chat, embeddings and the Responses API, which is what openai-agents uses; the agents SDK model calls appear as LLM spans without extra work.
- `cx.step` works as sync/async context manager and as a decorator on (async) generators; the decorator is how a streamed answer stays inside one step.
- `capture_spans(install, shutdown)` hands `install` the exporter to pass to `init(exporter=...)`.

- (3b) `run_checks` runs FT-01..07 and FT-09..11 only; FT-08 and FT-12 are separate functions (F-22).
- (3b) `record_fallback` reason must be an error category (F-21).
- (3b) The span kind is read from `openinference.span.kind` (or derived from `gen_ai.operation.name`); `contract.OPERATION_TO_KIND` is the map. `contract.is_content_key` says which attributes the capture mode controls.
- (3b) Redaction applies to span names, `exception.message` and `exception.stacktrace` too (truncated at about 2 000 and 4 000 characters); it was not documented.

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

Context: the client sends `context.session_id` and `context.scenario_id` in the chat request body (the library reads no headers unless `add_header_context(app)` is added, which the demo does: optional `X-Run-Id` / `X-Session-Id` / `X-Scenario-Id`, body values win over headers). Defaults: a new `session-<uuid>` per request and scenario `adhoc`. `run_id` is a fresh uuid per request, shared by the handler and the stream generator; `workflow_name` is `rag_advanced` or `rag_simple`; `feature` is `chat` or `chat_stream`.

Not instrumented (deliberate): httpx client spans (duplicates), ASGI send/receive, prompt building, pydantic validation, the N+1 item fetch loop (visible through the SQL spans), `/items`, `/similar`, `/search` endpoints (server and SQL spans only), the frontend (it does not send a `session_id`; follow-up). No wrapper chain step: the HTTP server span is the root.

Existing tracing:

- Azure Monitor, `OpenAIInstrumentor` (OpenLLMetry) and the app's `SQLAlchemyInstrumentor` setup now run only with `TELEMETRY_BACKEND=azure` (the default only when the library is not installed and `APPLICATIONINSIGHTS_CONNECTION_STRING` is set). Exactly one backend is active, so no duplicate spans and nothing reaches Application Insights while createx is active.
- openai-agents tracing stays disabled (`set_tracing_disabled(True)`), so nothing is sent to OpenAI; the model calls are traced by the OpenAI instrumentor.
- The OTLP endpoint comes from `CREATEX_OBSERVE_ENDPOINT` (or `OTEL_EXPORTER_OTLP_*`); the library default is `localhost:4318`.

Not wired: Azure/azd infra variables (`infra/`, workflow); this is a local demo only. The OpenRouter chat path is untested with the library.

## Viewer findings

Stage 2 smoke request (`scenario_id=stage2-smoke`, `session_id=stage2-session-2`, advanced flow), trace `c5dbf0c9969f22b344711307a6ad5d8d`, 13 spans, root `POST /chat`. All three viewers received all 13 spans.

- Phoenix (project `default`): 13 spans, root `POST /chat`. Kinds mapped from `openinference.span.kind`: AGENT x2, LLM x2, EMBEDDING, RETRIEVER, TOOL; the root and SQL spans show kind UNKNOWN (no openinference kind on plain server/db spans). `session.id` groups into sessions (GraphQL shows `stage2-session-1` and `-2`, 1 trace each). `createx.scenario.id` is a plain attribute on every span. Token counts shown (`llm.token_count.*`, 1100 and 411). No cost: a local Ollama model has no price (no `createx.cost.amount`). SQL spans are shown as `SELECT`/`WITH`/`connect`, noisy but harmless.
- Langfuse (v2 observations API, `events_only` mode): 13 observations; types GENERATION x2 (model, `usageDetails` input/output), EMBEDDING, RETRIEVER, TOOL, AGENT x2, SPAN (root and SQL). `sessionId` is mapped from `session.id` on every observation. Scenario, run id, workflow, feature and capture mode appear only as metadata (`attributes.createx.scenario.id`, ...), so scenario cannot be used as a first-class filter, only as metadata. `userId` is empty (the app sends none). Cost: `totalCost` is null, same reason as Phoenix (no price for the local model), so the `createx.cost.amount` to `langfuse.observation.cost_details` mapping could not be exercised. Input/output are present (redacted capture).
- Sentry (SaaS, spans dataset, project `rag-demo-azure-samples`): 13 spans for the trace; one `http.server` transaction (`POST /chat`), `gen_ai.invoke_agent` x2, `gen_ai.chat` x2 (model, token counts 411 and 1100), `gen_ai.embeddings`, `gen_ai.retrieval`, `gen_ai.execute_tool`, `db` x5. `createx.scenario.id`, `session.id`, `createx.run.id` are queryable as `tags[...]`. Sentry shows the full SQL text as description (the bound embedding is a parameter, so it is not in the text). The retrieval span has no description. The Sentry API took about a minute to show the spans, and a query with `project=<id>` and a 1h period returned nothing while `project=-1` with 24h worked.
- Collector logs: no export errors after the Sentry URL fix (F-11); before it, Sentry exports were dropped with 404 (the first trace `d52eefe0...` therefore exists in Phoenix and Langfuse, not in Sentry).

- Stage 3a: `exporter=` / `Tee` pattern, `Expectation` fields and multi-run checks are in code only (`conformance/expectation.py`, `checks.py`); the guide documents FT-11/FT-12 but not that `run_checks` never runs FT-12 or FT-08 by itself.

### Stage 3b: what each viewer shows per scenario type (full run, 26 traces, all complete in all three)

Counts were checked by API for every exported trace (spans found equal spans exported in Phoenix, Langfuse and Sentry, no span dropped, including the single-span 422 trace and the 27-span `top=20` trace). Sentry ingestion lag was under one minute.

| scenario type | Phoenix | Langfuse | Sentry |
|---|---|---|---|
| Happy path (S01-S03) | Full tree, kinds AGENT/LLM/TOOL/EMBEDDING/RETRIEVER mapped from `openinference.span.kind`; root and SQL spans show kind UNKNOWN. Token counts on LLM spans. | Tree of observations; LLM calls become GENERATION with model and `usageDetails`; root and SQL are plain SPAN. No cost shown (there is no price source). | Spans dataset only: `http.server`, `gen_ai.invoke_agent`, `gen_ai.chat`, `gen_ai.embeddings`, `gen_ai.execute_tool`, `db`; token counts as `gen_ai.usage.*`. Readable as a waterfall, no GenAI-specific view of messages. |
| Errors (S12-S14, S16, S18, S20) | ERROR status on the whole chain, status message on every span; root kind UNKNOWN, so the red chain has to be expanded to the leaf by hand. Best view for "walk down to the deepest red span". | `level=ERROR` and `statusMessage` per observation; the leaf EMBEDDING/GENERATION carries the real 404 text. No "root cause" cue. | `span.status=error` on the chain. The OTLP spans do not create Sentry issues (errors dataset empty for the S16 trace), so there is no alert or grouping; only the span view. |
| Sessions (S09) | `session.id` is an attribute on every span; the Sessions page was not checked. | `sessionId` is mapped on every observation (Sessions list not served in v4 events-only mode: `/api/public/sessions` returned 404, so grouping was checked per observation). | No session concept; `session.id` is a span attribute. |
| Latency (S15, S17, S19) | Waterfall makes the owner obvious (LLM 6 s, embedding 4 s, blocked SQL). SQL spans are named only `WITH` / `SELECT` / `connect` (F-08). | Per-observation latency; fine for finding the long one, no waterfall. | Waterfall with span durations; best of the three for "which span is long". |
| Privacy (S10, S11) | Checked on the exported spans (API): `input.value` holds `[REDACTED:...]` tokens in `redacted` mode and no content attribute exists in `none` mode. The UI panels were not checked. | Not checked in the UI. | Not checked in the UI. |
| Client error (S21) | One span, status UNSET, found by `session.id`. | One SPAN with the session id. | One `http.server` span, status ok (4xx is not an error for a server span). |
| Fallback / empty retrieval (S05 before it was removed, S06) | The spans API returns the events (`createx.fallback`, `createx.retrieval.empty`); the UI was not checked. | Not checked in the UI (the default v2 observation fields do not include the scenario id). | Not checked. |

Cost is not shown anywhere: Ollama has no price, the runner does not invent one (S25 not covered).

## Setup notes

Stage 0 (baseline, no observability):

- Ollama: requests to the Ollama machine by hostname returned HTTP 403 (Ollama Host-header check). Use the machine's IP address in `OLLAMA_ENDPOINT` (`http://<ollama-ip>:11434/v1`).
- Postgres: new root `docker-compose.yaml` (project name `rag-postgres-openai-python`, pgvector/pgvector:pg16). Host port 5432 is taken, so it is published on 127.0.0.1:5433; `.env` uses `POSTGRES_HOST=localhost:5433` (the port rides along in the SQLAlchemy URL). 101 items seeded; `embedding_nomic` comes from `seed_data.json`, no re-embedding.
- The backend fails at startup unless the frontend is built (`src/backend/static/assets` is mounted); run `npm install && npm run build` in `src/frontend`.
- OpenRouter: the app had no generic OpenAI-compatible chat path, so `OPENAI_CHAT_HOST=openrouter` was added (`openai_clients.py`, `dependencies.py`) with `OPENROUTER_ENDPOINT`, `OPENROUTER_KEY`, `OPENROUTER_CHAT_MODEL`. Not exercised yet (no key). Note the app talks to the Responses API (`/v1/responses`, via openai-agents `OpenAIResponsesModel`); Ollama serves this, OpenRouter's Responses endpoint is beta, so it may need checking when a key exists.
- gemma4:e4b tool-calling quirk: the query-rewrite step is a function tool (`search_database`, `stop_on_first_tool`). Gemma often sends a placeholder string (`""`, `"any"`, `"All Brands"`) for unused optional `brand_filter`/`price_filter` instead of omitting them. Pydantic validation then fails, the SDK returns an error string as the tool output, and `/chat` returns `'str' object has no attribute 'query'` (about 50% of requests). Fix in `rag_advanced.py`: the tool accepts `Union[Filter, str]` and treats a string as no filter. (A `BeforeValidator` annotation was ignored by the SDK's schema handling.) This slightly widens the tool JSON schema.
  - **Removed later.** The widened schema (`Filter | str`) made gpt-oss (`gpt-oss:20b` on Ollama, `openai/gpt-oss-20b:free` on OpenRouter) send malformed filter values instead of the filter object, which broke the advanced flow. The tool is back to `Optional[PriceFilter]` / `Optional[BrandFilter]` and the coercion and its `createx.fallback` event are gone; scenario S05 is now not covered. With gemma4 the placeholder quirk fails the request again.
- Response latency with gemma4:e4b: roughly 4-15 s per `/chat`.
- Existing telemetry in the app (for stage 1): `fastapi_app/__init__.py` enables `azure-monitor-opentelemetry` (`configure_azure_monitor`), `OpenAIInstrumentor` (opentelemetry-instrumentation-openai) and `SQLAlchemyInstrumentor`, only when `APPLICATIONINSIGHTS_CONNECTION_STRING` is set; `rag_advanced.py` calls `set_tracing_disabled(True)` for the openai-agents SDK. All left untouched, inactive in this env.
- Dev commands: see `DEV_SETUP.md`.

Stage 1 (library integration):

- Install: `CREATEX_OBSERVE_PATH=/path/to/createx-observe scripts/install_observe.sh` (adds `src/backend/requirements-observe.txt`, removes the conflicting Azure Monitor / OpenLLMetry packages from the venv). `pip check` in that venv reports the app's own requirements as unmet; expected.
- Host port 4318 (default OTLP) is taken by another service, so `.env` points the endpoint at the closed port `127.0.0.1:14318` until the collector exists (spans are dropped without errors; FT-08 verifies this).
- Unit tests that need Postgres (`tests/test_api_routes.py`, `tests/test_postgres_searcher.py`) use `localhost:5432`, which is another service on this host; they were not run. `tests/test_observability.py` and the DB-free tests were.
- Conformance: `python scripts/conformance_check.py` (see `DEV_SETUP.md`). Last run: FT-01 to FT-11 pass for `/chat` and `/chat/stream`, advanced flow (13 spans each); simple flow passes FT-01..07, 09..11.

Stage 2 (viewers):

- `observability/` is a copy of the library's `deploy/` plus `name: cxo-demo` in `compose.yaml`; `.env`, `.credentials` and `data/` are git-ignored by its own `.gitignore`. Generated by `observability/scripts/init-env.sh --viewers phoenix,langfuse,sentry` (credentials file: `observability/.credentials`).
- Ports remapped in our `.env`: collector 14317/14318, Phoenix 16006, Langfuse 3000 (free). The app's `CREATEX_OBSERVE_ENDPOINT` is now `http://127.0.0.1:14318`.
- Start/stop: `scripts/stack.sh up|down|status|logs`. `down` runs `stop`, never `down -v`, so volumes survive.
- The app Postgres container was not recreated by this stage (same container, unchanged start time).

Stage 3a (scenario design): `DEMO.md` holds the catalogue. Experiments run in-process with real Ollama/Postgres (nothing committed): wrong chat/embedding model names give real Ollama 404s; a closed `POSTGRES_HOST` port gives `ConnectionRefusedError`; `LOCK TABLE items` plus a role `statement_timeout` gives a real `QueryCanceledError` (role setting reset afterwards, `pg_db_role_setting` empty). Chat and embeddings share `OLLAMA_ENDPOINT`, so per-dependency faults need optional `OLLAMA_CHAT_ENDPOINT`/`OLLAMA_EMBED_ENDPOINT` (planned for 3b).

Stage 3b (demo runner):

- Run: `.venv/bin/python demo/run_scenarios.py` (see DEMO.md). `demo/.env.local` (git-ignored, mode 600) holds `SENTRY_API_BASE`, `SENTRY_ORG`, `SENTRY_AUTH_TOKEN` for the viewer check; `observability/.env` and `.credentials` are read by path only.
- `observability/.env` values carry trailing `  # comment` text; strip it when parsing (a plain `dotenv` read gave Langfuse 401).
- Phoenix has auth on: log in at `POST /auth/login` (`admin@localhost`, `PHOENIX_ADMIN_PASSWORD`) and keep the cookie; spans: `GET /v1/projects/default/spans?limit=1000&cursor=...` (no trace filter, filter on `context.trace_id`).
- Langfuse v4 events-only mode: `/api/public/traces/<id>` returns 404 by design; use `GET /api/public/v2/observations?traceId=<id>&limit=1000` with the project keys (basic auth).
- Sentry SaaS: `GET /api/0/organizations/<org>/events/?dataset=spans&query=trace:<id>&field=id&project=-1&statsPeriod=24h&per_page=100`.
- Database faults need the same role as the app: `LOCK TABLE items ... ACCESS EXCLUSIVE` and `ALTER ROLE admin SET statement_timeout='2s'` (reset after each scenario and at the start of every run; applies to new connections only, which is why each scenario starts a fresh app).
- Secrets incident (disclosed): while looking for a Sentry token in stage 3b I printed two lines of `observability/.credentials` (the generated UI passwords) and the Sentry user token from the T3 secrets file into this session's output. Nothing was committed. Rotate the Sentry token, and the Phoenix/Langfuse UI passwords if the session log is shared.
- Two optional app settings were added: `OLLAMA_CHAT_ENDPOINT` and `OLLAMA_EMBED_ENDPOINT` (default `OLLAMA_ENDPOINT`), documented in `.env.sample`, needed so one fault does not hit both model calls.

## Failure coverage (FT-13), validated on the demo

- Declared kinds: LLM, EMBEDDING, RETRIEVER, TOOL, AGENT. Requirements from the S01 trace (S02 gives the same): `LLM:chat gpt-oss:20b`, `EMBEDDING:embeddings nomic-embed-text`, `RETRIEVER:retrieval postgres_items`, `TOOL:execute_tool search_database`, `request.invalid`. The ids carry the real model name, so a scenario that breaks a step by a wrong model name (S13, S16) does not cover it.
- Gaps found and filled with the demo's own fault tools: no scenario made the embedding fail under its real name (S27, closed embedding port) or the search TOOL step itself fail (S28, database down in the advanced flow). S12 fails the Searcher AGENT, a container, so it is not a requirement.
- No overrides: the app answers HTTP 200 with an error body but marks the root failed (`record_request_error`); it has no fallback or retry.
- Run: `.venv/bin/python demo/run_scenarios.py --coverage --no-verify-viewers`. Result: all five covered, maturity silver. No visibility bug in the app code was found by FT-13.
- Library follow-ups from this validation, both fixed: FT-06 exempts a rejected request (F-17, S21 no longer needs an allowance), and a new error category `dependency_error` for database and connection failures outside model calls (S28's tool and retriever errors were `unknown`, now `dependency_error`). A Postgres statement timeout (`QueryCanceledError`) stays `timeout` (S20).
