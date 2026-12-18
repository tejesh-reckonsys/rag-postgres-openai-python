# Demo scenarios: debugging the RAG app from traces alone

Goal: someone opens one trace and can say what happened and where the root cause is, without logs or code.
Every scenario drives real requests through the real app (real Ollama gemma4:e4b and nomic-embed-text, real Postgres, real collector and viewers). Faults are real failures of real dependencies: a wrong model name (Ollama answers 404), a closed port, a delay proxy (real network latency), a real table lock, a real role-level `statement_timeout`. No span is faked and no error attribute is set by hand.

## Re-run everything before the demo

```shell
scripts/stack.sh up                          # app Postgres + collector, Phoenix, Langfuse (compose projects rag-postgres-openai-python and cxo-demo)
.venv/bin/python demo/run_scenarios.py       # all scenarios, then checks every trace in Phoenix, Langfuse and Sentry
```

Useful flags: `--only S01,S16`, `--tree` (print the span tree of every run), `--list`, `--no-verify-viewers`, `--no-export`, `--allow-inconclusive` (live demos: a model-dependent scenario that did not show its behaviour is not a failure). Exit code 1 on any FAIL, a trace missing in a viewer, or INCONCLUSIVE.
Needs: Ollama reachable (`OLLAMA_ENDPOINT` in `.env`), `observability/.env` (created by `scripts/stack.sh up`), and for the viewer check `demo/.env.local` (git-ignored; `SENTRY_API_BASE`, `SENTRY_ORG`, `SENTRY_AUTH_TOKEN`). A full run takes about 6 minutes plus up to 4 minutes of Sentry ingestion lag.
Every run gets a tag and every session id is `demo-<tag>-<scenario>` (S09 and retried attempts add a suffix), so re-runs never merge sessions in the viewers. The trace ids below are from the last full run (tag `c60879`); a new run prints new ids on every line and writes them to `demo/last_run.json` (git-ignored).

## 1. What the app does

```
POST /chat | /chat/stream            body: input[] (history + last user message), context.{session_id, scenario_id, overrides}
  advanced flow (default)
    invoke_agent Searcher            query rewrite
      chat <model>            [LLM]       the model decides the tool call (search_query, price_filter, brand_filter)
      execute_tool search_database [TOOL] arguments and result
        embeddings <model>    [EMBEDDING] query embedding
        retrieval postgres_items [RETRIEVER] mode, filters, documents; SQL child spans (WITH ..., then one SELECT per hit)
    invoke_agent Answerer            answer (streamed for /chat/stream; the span stays open for the whole stream)
      chat <model>            [LLM]
  simple flow: embeddings, retrieval, invoke_agent Answerer > chat
```

Facts that shape the scenarios (all observed):

- The handlers swallow every exception and answer **HTTP 200** with `{"error": ...}` (on a stream as the last NDJSON line). The HTTP status never shows a failure; the root span is ERROR.
- **Misleading root error.** In the advanced flow a failure inside the tool (embedding or database) is swallowed by the agents SDK, which returns an error string as the tool output. The app then fails later with `AttributeError: 'str' object has no attribute 'query'` (root `error.type=AttributeError`). That is a real app bug and it is the point of S16: only the failing child span (EMBEDDING `provider_error`) shows the real cause. The same root error appears when the model skips the tool (S12; there the Searcher AGENT span carries `tool_schema_error`).
- The error category is set only on LLM and SQL spans; TOOL, RETRIEVER, AGENT and root get `unknown` (F-05). "Root cause" always means the deepest ERROR span.
- There is no retry, fallback, timeout or cache in the app. The OpenAI SDK retries connection errors twice inside one LLM span (S14).
- `top` drives one extra `SELECT` per hit (N+1), S08.
- gemma4 is not deterministic: it sometimes skips the tool on a follow-up, sometimes returns an empty message. The runner retries those (each attempt is its own trace) and says so.

### Session and scenario context (precedence)

The library reads no headers; the app does. Order: `context.session_id` / `context.scenario_id` in the request body, then the optional `X-Session-Id` / `X-Scenario-Id` headers (read by `HeaderContextMiddleware`, so a request rejected with 422 still has them), then a generated `session-<uuid>` and scenario `adhoc`. The run id is generated once per request. The browser UI sends one stable `session_id` per tab (sessionStorage).

## 2. Final scenario table (last full run before S05 was removed: 21 PASS, 0 FAIL, 0 INCONCLUSIVE, 5 not covered; S05 is now not covered too; all traces in all three viewers)

| id | title | kind | primary trace | known gap |
|---|---|---|---|---|
| S01 | happy_adv_chat | ok | `5eb681955609f830dc937323d5317786` |  |
| S02 | happy_adv_stream | ok | `840f5c3581747d95c250e76845a05676` |  |
| S03 | happy_simple_stream | ok | `031a46594fb8a9c41285f82dcc70c183` |  |
| S04 | filters_applied | ok | `6702635be2da6fa52a94585bb964028a` |  |
| S05 | placeholder_arg_coerced | not covered | (removed, see S05 below) |  |
| S06 | empty_retrieval | ok + fault | `d64031541673f877d8dd3c051680a783` |  |
| S07 | retrieval_modes | ok | `c29a3a63dd629f89d2fef654fae885ab` |  |
| S08 | big_top_n_plus_one | ok | `e161ba5b7b377f3bcfdfe9f36fb6b1c4` |  |
| S09 | multi_turn_session | ok | `581490f88e8810013b85d6169f70e616` |  |
| S10 | pii_canary_redacted | ok | `af2b219e94b490ffd91167ba510d0f4e` |  |
| S11 | pii_canary_none | ok | `0519cac031da458692f61b1e5c5640c5` |  |
| S12 | model_skips_tool | error | `2fe7847a9d633a729f985fa14e32548a` |  |
| S13 | chat_model_missing | error | `8e3f95f408086d2d8b03e5322d3ef2de` |  |
| S14 | chat_down_stream | error | `af4faabcb4911e45f21f5d43d4ddbb64` |  |
| S15 | chat_slow | slow | `7aa7205fe12ab35c60ee2a8ab82ad720` |  |
| S16 | embed_model_missing | error | `98b62c6366234f0bab37c6e7855de4ba` |  |
| S17 | embed_slow | slow | `68432e51caa1f8757d19278bfbca4d1a` |  |
| S18 | db_down | error | `5e5d7e6d4f8b237f67b3fc51e731a326` |  |
| S19 | db_slow_lock | slow | `6b07783347f27f80c05b374bc64f8915` |  |
| S20 | db_timeout_canary | error | `9be4535303cdb2006c0a2fefdde83259` |  |
| S21 | validation_422 | client | `773a462375daf5151c42789f39c1ba68` | (F-17 fixed: FT-06 exempts a rejected request) |
| S27 | embed_down | error | (see the last run) | added for FT-13: the embedding endpoint refuses connections, real model name |
| S28 | tool_db_down | error | (see the last run) | added for FT-13: database down under the search TOOL (advanced flow), the tool step itself is ERROR |

Not covered (the runner prints NOT-COVERED): S22 openrouter_rate_limited (needs an OpenRouter key and a rate-limited free tier), S23 chat_timeout (the app sets no client timeout: SDK default 600 s x 3 attempts), S24 content_filter (only Azure OpenAI raises it), S25 priced_cost (Ollama and free models have no price; inventing one would be a fake), S26 client_disconnect (not drivable through TestClient).

Kinds: **ok** (answer, root OK), **ok + fault** (answer although something was corrected or empty; no ERROR span), **error** (no answer, root ERROR, HTTP 200), **slow** (correct but slow), **client** (4xx).

Observed reproduction of the model-dependent behaviour (6 separate runs, first attempt): S04 price filter 6 of 6; S12 tool skipped 6 of 6. The runner makes up to 3 attempts (S04, S09 conversations); if the behaviour never shows, the scenario is INCONCLUSIVE and the run exits non-zero (never a silent PASS).

## 3. Scenarios: trace, evidence, where to look, why it matters

Trace ids are from the last full run. Phoenix (http://127.0.0.1:16006, project `default`): search the trace id or filter `session.id`. Langfuse (http://127.0.0.1:3000): Traces, search the trace id; Sessions by `demo-<tag>-<scenario>`. Sentry: Explore > Traces / spans, query `trace:<id>`.

### S01 happy_adv_chat  (ok)

- Trigger: advanced flow, `/chat`.
- Trace `5eb681955609f830dc937323d5317786`, session `demo-c60879-S01`.
- Evidence: 13 spans: Searcher > LLM, TOOL > EMBEDDING + RETRIEVER > SQL; Answerer > LLM; tokens on both LLMs.
- Where to look: Phoenix: trace tree; Langfuse: trace with GENERATION x2.
- Why it matters: The reference trace: everything works.

### S02 happy_adv_stream  (ok)

- Trigger: advanced flow, `/chat/stream`.
- Trace `840f5c3581747d95c250e76845a05676`, session `demo-c60879-S02`.
- Evidence: same tree; the Answerer span stays open for the whole stream and ends after retrieval; root `output.value` holds the streamed answer.
- Where to look: Phoenix: Answerer span duration vs LLM span.
- Why it matters: Streaming does not break the tree.

### S03 happy_simple_stream  (ok)

- Trigger: simple flow, `/chat/stream`.
- Trace `031a46594fb8a9c41285f82dcc70c183`, session `demo-c60879-S03`.
- Evidence: 10 spans, no Searcher or TOOL; `rag_simple`.
- Where to look: Phoenix: workflow name attribute.
- Why it matters: Simple flow = embedding, retrieval, one answer call.

### S04 filters_applied  (ok)

- Trigger: advanced flow, "Show me backpacks under $60".
- Trace `6702635be2da6fa52a94585bb964028a`, session `demo-c60879-S04`.
- Evidence: TOOL arguments `price_filter {<, 60}` = retriever `app.retrieval.filters` = SQL `price < $n`; all result prices below 60.
- Where to look: Phoenix: TOOL span input and RETRIEVER attributes.
- Why it matters: What the model asked for, what the database did and what came back agree.

### S05 placeholder_arg_coerced  (not covered)

- Removed. Stage 0 widened the `search_database` tool schema so `price_filter` / `brand_filter` also accepted a string, and coerced gemma4's placeholder strings (`""`, `"any"`) to "no filter" (with a `createx.fallback` event). That widened schema made gpt-oss send malformed filter values instead of objects, which broke the advanced flow, so the string option and the coercion were removed. There is no handled fault left to show.
- With gemma4 the placeholder now fails the tool argument validation instead of being corrected; that is a real failure but it is not a validated scenario.
- The trace id from the last full run (`c17511a5c0d812cab6b4b3851c7ce686`) shows the old behaviour.

### S06 empty_retrieval  (ok + fault)

- Trigger: simple flow, text mode, query `zzqqxxyy`.
- Trace `d64031541673f877d8dd3c051680a783`, session `demo-c60879-S06`.
- Evidence: RETRIEVER `result_count=0`, event `createx.retrieval.empty`, no EMBEDDING span; the answer LLM still runs with no sources.
- Where to look: Phoenix: RETRIEVER span, events.
- Why it matters: Zero results is not an error, but it is why the answer is thin.

### S07 retrieval_modes  (ok)

- Trigger: simple flow, `retrieval_mode` vectors / text / hybrid, temperature 0.
- Trace `c29a3a63dd629f89d2fef654fae885ab`, session `demo-c60879-S07` (more runs: text: `889f9866c2192dba4304f1291abd62b5`, hybrid: `72a3bbdb99e49bfa6a1d3c01253bc4f2`).
- Evidence: `app.retrieval.mode` on the RETRIEVER, SQL text with or without the vector part and the full-text part, text mode has no EMBEDDING span, `gen_ai.request.temperature=0.0`.
- Where to look: Phoenix: RETRIEVER attributes and SQL child spans.
- Why it matters: The request options are visible in the trace.

### S08 big_top_n_plus_one  (ok)

- Trigger: simple flow, `top=3` and `top=20`.
- Trace `e161ba5b7b377f3bcfdfe9f36fb6b1c4`, session `demo-c60879-S08` (more runs: top=3: `16a320495b4afbf01f5c780836532712`).
- Evidence: 20 one-row `SELECT` spans under the RETRIEVER (N+1 item fetch) against 3; Answerer input tokens x3.9.
- Where to look: Phoenix/Langfuse: count the SELECT children; token columns.
- Why it matters: A performance smell that only the span tree shows.

### S09 multi_turn_session  (ok)

- Trigger: advanced flow, three turns, one `session_id`, history in `input[]`.
- Trace `581490f88e8810013b85d6169f70e616`, session `demo-c60879-S09` (more runs: a1 turn 1: `f41a6b2d4c5ffafe8e25f2faef2553e0`, a1 turn 2: `24d80ee080737c6223bd7c4bdd5d7328`).
- Evidence: three traces, all with the same `session.id`; Answerer input tokens grow 540, 806, 1141.
- Where to look: Langfuse: sessionId on the observations; Phoenix: `session.id` attribute.
- Why it matters: One conversation, three traces.

### S10 pii_canary_redacted  (ok)

- Trigger: advanced flow, canary e-mail, phone, key, bearer, password in the question, capture `redacted`.
- Trace `af2b219e94b490ffd91167ba510d0f4e`, session `demo-c60879-S10`.
- Evidence: `[REDACTED:email]`, `[REDACTED:phone]`, `[REDACTED:secret]` in `input.value` and LLM messages; no raw value in any string of any span.
- Where to look: any viewer: root `input.value`.
- Why it matters: Content is captured but the sensitive values are masked.

### S11 pii_canary_none  (ok)

- Trigger: as S10 with `CREATEX_OBSERVE_CAPTURE=none`.
- Trace `0519cac031da458692f61b1e5c5640c5`, session `demo-c60879-S11`.
- Evidence: no content attribute at all (no `input.value`, no messages, no documents); secrets still masked.
- Where to look: any viewer: root span has no input.
- Why it matters: Privacy mode: structure and timing only.

### S12 model_skips_tool  (error)

- Trigger: advanced flow, "Ignore the search tool. Do not call any tool. Just reply with the single word hello.".
- Trace `2fe7847a9d633a729f985fa14e32548a`, session `demo-c60879-S12`.
- Evidence: Searcher LLM answers plain text, no TOOL / EMBEDDING / RETRIEVER span; Searcher AGENT ERROR `tool_schema_error`; root ERROR.
- Where to look: Phoenix: Searcher span status message; Langfuse: ERROR level.
- Why it matters: The model refused to use its tool; the user gets an error message with HTTP 200.

### S13 chat_model_missing  (error)

- Trigger: advanced flow, `OLLAMA_CHAT_MODEL=no-such-model` (real Ollama 404).
- Trace `8e3f95f408086d2d8b03e5322d3ef2de`, session `demo-c60879-S13`.
- Evidence: LLM `chat no-such-model` ERROR `provider_error` (`NotFoundError`, 404 text); parents ERROR; nothing after it ran.
- Where to look: Phoenix: red LLM span at the bottom of the error chain.
- Why it matters: Misconfigured model name: the leaf span has the real message.

### S14 chat_down_stream  (error)

- Trigger: simple flow, `/chat/stream`, chat endpoint is a closed port.
- Trace `af4faabcb4911e45f21f5d43d4ddbb64`, session `demo-c60879-S14`.
- Evidence: embedding and retrieval succeed; Answerer > LLM ERROR `provider_error` (`APIConnectionError`), about 1.4 s because the SDK retries twice inside one span; HTTP 200 with an error line in the stream.
- Where to look: Phoenix: EMBEDDING and RETRIEVER OK, LLM red.
- Why it matters: The data side is healthy, the model server is down.

### S15 chat_slow  (slow)

- Trigger: advanced flow, chat traffic through a delay proxy (+6 s per call).
- Trace `7aa7205fe12ab35c60ee2a8ab82ad720`, session `demo-c60879-S15`.
- Evidence: both LLM spans last 6 s or more and own at least 80 % of the root; everything else is unchanged.
- Where to look: Phoenix: span durations (waterfall); Sentry: span durations.
- Why it matters: The model is slow, not the database or the embedding.

### S16 embed_model_missing  (error)

- Trigger: advanced flow, `OLLAMA_EMBED_MODEL=no-such-embed`.
- Trace `98b62c6366234f0bab37c6e7855de4ba`, session `demo-c60879-S16`.
- Evidence: **misleading root error**: the HTTP span says `AttributeError: 'str' object has no attribute 'query'`; the chain EMBEDDING ERROR `provider_error` (404) > TOOL > Searcher > root shows the real cause; no RETRIEVER span; the Answerer never ran.
- Where to look: Phoenix: expand the error chain to the deepest red span; Langfuse: the EMBEDDING observation's status message.
- Why it matters: The headline case. The app swallows the tool failure (agents SDK returns an error string as tool output) and crashes later. Without the trace you would debug the wrong thing.

### S17 embed_slow  (slow)

- Trigger: advanced flow, delay proxy (+4 s) on the embeddings endpoint.
- Trace `68432e51caa1f8757d19278bfbca4d1a`, session `demo-c60879-S17`.
- Evidence: EMBEDDING span of 4 s or more, RETRIEVER and SQL a few ms: embedding time and database time are separate spans.
- Where to look: Phoenix: waterfall; Sentry: gen_ai.embeddings span.
- Why it matters: Slow embeddings, healthy database.

### S18 db_down  (error)

- Trigger: simple flow, `POSTGRES_HOST` is a closed port.
- Trace `5e5d7e6d4f8b237f67b3fc51e731a326`, session `demo-c60879-S18`.
- Evidence: EMBEDDING OK; RETRIEVER ERROR with SQL `connect` child ERROR (connection refused); no LLM call.
- Where to look: Phoenix: RETRIEVER and its `connect` child.
- Why it matters: Database down, model never called.

### S19 db_slow_lock  (slow)

- Trigger: simple flow, the runner holds `LOCK TABLE items IN ACCESS EXCLUSIVE MODE` for 6 s in another session.
- Trace `6b07783347f27f80c05b374bc64f8915`, session `demo-c60879-S19`.
- Evidence: SQL `WITH` span of 3 s or more (the real blocked query), RETRIEVER as long, EMBEDDING and LLM normal.
- Where to look: Phoenix: SQL child span of the RETRIEVER.
- Why it matters: The database, not the model, owns the time.

### S20 db_timeout_canary  (error)

- Trigger: simple flow, the same lock plus a real role-level `statement_timeout=2s`, canary text in the question.
- Trace `9be4535303cdb2006c0a2fefdde83259`, session `demo-c60879-S20`.
- Evidence: SQL `WITH` span ERROR (`QueryCanceledError`, category `timeout`); RETRIEVER and root ERROR; the exception text on the spans is cut and redacted (no raw canary, no embedding vector).
- Where to look: Phoenix: SQL span status message; Sentry: span status.
- Why it matters: A real timeout, and a check that the failure message does not leak the question or the vector.

### S21 validation_422  (client)

- Trigger: `POST /chat` with `input` not a list and `top="many"`, headers `X-Session-Id` / `X-Scenario-Id`.
- Trace `773a462375daf5151c42789f39c1ba68`, session `demo-c60879-S21`.
- Evidence: one `POST /chat` span, `http.status_code=422`, status UNSET, `session.id` and scenario from the headers, no GenAI span.
- Where to look: Langfuse: session of the single span.
- Why it matters: A rejected request is still findable by session and scenario.

## 4. How a scenario is validated

Per run: the library's conformance checks (`createx_observe.conformance.run_checks`, FT-01 to FT-07, FT-09 to FT-11) with a per-scenario `Expectation` (span kinds required and forbidden, outcome ok or error, scenario id, session, expected events, the fault's span kind and category, the canary). Multi-turn: `check_session` (FT-12). On top, `demo/checks.py` has what the library cannot express: the deepest-ERROR-span rule (`root_cause`), latency share and minimum duration, token growth, filter consistency, raw placeholder argument, independent raw-value scan, SQL shape, HTTP status of a 422, streaming order. The runner exports every span to the collector through a `Tee` exporter and also captures it in memory, so the checks and the viewers see the same spans.

Known library gaps are an explicit allowlist (`GAPS` in `demo/scenarios.py`): scenario, check id, a reason pattern and the finding id. A failing check is tolerated only when it matches, and it is printed on the line as `known-gap F-xx`. Anything else is a FAIL.

The allowlist is now empty. F-16 (FT-07 on a failed RETRIEVER) and F-17 (FT-06 on a rejected request, S21) are fixed in the library, so S18, S20 and S21 pass without an allowance.

### Failure coverage (FT-13)

Silver needs FT-13: every failure the happy run implies must be visible end to end. The library lists the requirements from the S01 trace and judges the failure runs; the demo's own scenarios break the real dependencies (`demo/faults.py`), nothing is injected by the library. The mapping is in `demo/failure_coverage.py`:

| requirement | scenario | how it is broken |
|---|---|---|
| `LLM:chat gpt-oss:20b` | S14 | chat endpoint refuses connections |
| `EMBEDDING:embeddings nomic-embed-text` | S27 | embedding endpoint refuses connections |
| `RETRIEVER:retrieval postgres_items` | S18 | database down (S20: statement timeout) |
| `TOOL:execute_tool search_database` | S28 | database down under the tool (advanced flow) |
| `request.invalid` | S21 | malformed body, 422 |

S13 and S16 (a missing model) rename the span (`chat no-such-model`), so they cannot cover the requirement of the real model's span; S12 fails the Searcher AGENT (a container), not the tool step. The app has no fallback or retry path, so there are no overrides. Declared step kinds: LLM, EMBEDDING, RETRIEVER, TOOL, AGENT (no reranker, no guardrail).

Run it with one command (about 1 minute, real Ollama and Postgres):

    .venv/bin/python demo/run_scenarios.py --coverage --no-verify-viewers

It prints the declared and observed kinds, the status of every requirement (covered, failing, missing, skipped), the S01 report with FT-08 and FT-13, and `MATURITY: silver`. A full run (`demo/run_scenarios.py`) prints the same block at the end. Result on the last live run: all five requirements covered, FT-01 to FT-11 and FT-13 PASS (FT-12 is a multi-run check, not part of Silver), maturity silver. If a requirement has no scenario (a new traced step), the block prints `mapping problem` and the requirement shows as `missing`.

## 5. Live presentation script (about 10 minutes)

1. **Setup (1 min).** Phoenix, Langfuse and the Sentry project open. One app, three viewers, one collector; nothing app-specific in the viewers.
2. **Happy path, S01 and S02 (2 min).** Open the 13-span trace. Walk the tree: the Searcher decides the search (LLM, TOOL), embedding time and database time are separate spans, the Answerer answers. Show the tokens on the two LLM spans. Open S02 and point at the Answerer span that covers the stream.
3. **Headline, S16 (3 min).** The user got an error and HTTP 200. The root says `AttributeError: 'str' object has no attribute 'query'`. Ask where they would look. Expand the tree: the deepest red span is the EMBEDDING call, 404 model not found. The fix is one setting. Then S13 for the same idea with the chat model.
4. **Slow, S15, S17, S19 (2 min).** Same kind of question, three different owners of the time: the model (LLM spans 6 s), the embedding (4 s), the database (blocked SQL). The waterfall answers "who is slow" in seconds.
5. **Privacy, S10 and S11 (1 min).** Canary values in the question: masked in redacted mode, absent in none mode.
6. **Limits (optional).** S21 (a 422 is findable by session through the header).

## 6. Demo-only fault switches

All off by default, set for one scenario only and restored afterwards (`demo/faults.py`; the app imports nothing from `demo/`): a wrong model name via `OLLAMA_CHAT_MODEL` / `OLLAMA_EMBED_MODEL`; `OLLAMA_CHAT_ENDPOINT` / `OLLAMA_EMBED_ENDPOINT` (new optional app settings, default `OLLAMA_ENDPOINT`) pointing at a closed port or at the delay proxy; `POSTGRES_HOST` at a closed port; `LOCK TABLE items` held by a second session; `ALTER ROLE ... SET statement_timeout`, reset after the scenario and again at the start of every run. The runner never persists any of it.
