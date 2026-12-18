"""The demo scenario catalogue as code. See DEMO.md for what each one shows and where to look.

Every scenario drives REAL requests through the real app (real Ollama, real Postgres). Faults are real failures of
real dependencies, switched on only for one scenario (see faults.py); no span is faked.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Callable, Optional

import checks as k
from createx_observe.conformance import Expectation, Fault
from faults import DelayProxy, TableLock, closed_port
from harness import CANARY, Ctx, Gap, Run, Verdict, build_payload, canary_text

OLLAMA = os.environ.get("OLLAMA_ENDPOINT", "http://localhost:11434/v1")

# --- documented library gaps (INTEGRATION_NOTES.md finding ids) --------------------------------------------------
# A failing library check is a FAIL unless it is listed here with the matching reason. Nothing else is tolerated.
GAPS: dict[str, list[Gap]] = {
}


@dataclass
class Scenario:
    id: str
    name: str
    kind: str  # ok | ok+fault | error | client | slow
    run: Optional[Callable[[Ctx, Verdict], None]]
    not_covered: Optional[str] = None
    max_attempts: int = 1  # model-dependent scenarios retry; each attempt is its own trace


def expect(sc: str, **kw) -> Expectation:
    """Expectation for an advanced-flow happy run, overridden per scenario."""
    params = dict(
        required_kinds={"LLM": 2, "EMBEDDING": 1, "RETRIEVER": 1, "TOOL": 1, "AGENT": 2},
        canary=CANARY,
        session_set=True,
        session_required=True,
        scenario_required=True,
        outcome="ok",
        scenario_id=sc,
    )
    params.update(kw)
    return Expectation(**params)


SIMPLE_KINDS = {"LLM": 1, "EMBEDDING": 1, "RETRIEVER": 1, "AGENT": 1}
BOOTS = "Which hiking boots do you have under $150?"


def payload(ctx: Ctx, sc: str, query: str = BOOTS, *, suffix: str = "", **kw) -> dict:
    return build_payload(query, session_id=ctx.session_id(sc, suffix), scenario_id=sc, **kw)


def request_answer(ctx: Ctx, v: Verdict, label: str, endpoint: str, body: dict, tries: int = 3, **kw) -> Run:
    """A request that should give an answer. gemma4 sometimes returns an empty message (ERROR: None); that is the
    model, not the scenario, so retry (each attempt is its own recorded trace) and say so."""
    for attempt in range(1, tries + 1):
        run = ctx.request(label if attempt == 1 else f"{label} retry {attempt}", endpoint, body, verdict=v, **kw)
        if not run.answer.startswith("ERROR: None"):
            return run
        v.notes.append(f"{label}: empty model answer on attempt {attempt}, retried")
    return run


def ok_response(v: Verdict, run: Run) -> bool:
    if run.status_code != 200 or run.failed:
        v.fail(f"[{run.label}] expected an answer, got HTTP {run.status_code} {run.answer[:120]!r}")
        return False
    return True


# --- working paths --------------------------------------------------------------------------------------------


def s01(ctx: Ctx, v: Verdict) -> None:
    run = request_answer(ctx, v, "run", "chat", payload(ctx, "S01"))
    if ok_response(v, run):
        v.checks(run, expect("S01"))


def s02(ctx: Ctx, v: Verdict) -> None:
    run = request_answer(ctx, v, "run", "stream", payload(ctx, "S02"))
    if ok_response(v, run):
        v.checks(run, expect("S02"), k.ordering_stream(run.spans))


def s03(ctx: Ctx, v: Verdict) -> None:
    run = request_answer(ctx, v, "run", "stream", payload(ctx, "S03", flow="simple"))
    if ok_response(v, run):
        v.checks(run, expect("S03", required_kinds=SIMPLE_KINDS, forbidden_kinds=frozenset({"TOOL"})), k.ordering_stream(run.spans))


def s04(ctx: Ctx, v: Verdict) -> None:
    """filters_applied: the model must send a price filter; TOOL args, retriever filter and results must agree."""
    for attempt in range(1, 4):
        run = ctx.request(f"attempt {attempt}", "chat", payload(ctx, "S04", "Show me backpacks under $60", suffix=f"-a{attempt}", top=5), verdict=v)
        if run.failed:  # the model broke the tool call (observed); not the behaviour under test, try again
            v.notes.append(f"attempt {attempt}: model failure, retried ({run.answer[:60]!r})")
            continue
        tools = k.select(run.spans, kind_="TOOL")
        args = json.loads(k.attr(tools[0], "gen_ai.tool.call.arguments", "{}")) if tools else {}
        if not args.get("price_filter"):
            v.notes.append(f"attempt {attempt}: the model sent no price filter")
            continue
        v.primary = run.trace_id
        v.notes.append(f"filter seen in attempt {attempt}")
        v.checks(run, expect("S04"), k.tool_filters_consistent(run.spans, limit=60.0))
        return
    v.inconclusive = "the model never sent a usable price filter in 3 attempts"


def s06(ctx: Ctx, v: Verdict) -> None:
    p = payload(ctx, "S06", "zzqqxxyy", flow="simple")
    p["context"]["overrides"]["retrieval_mode"] = "text"
    run = ctx.request("run", "chat", p, verdict=v)
    if not ok_response(v, run):
        return
    ret = k.select(run.spans, kind_="RETRIEVER")
    extras = []
    if not ret or k.attr(ret[0], "createx.retrieval.result_count") != 0:
        extras.append(f"retriever result_count is {k.attr(ret[0], 'createx.retrieval.result_count') if ret else None}, expected 0")
    v.checks(
        run,
        expect("S06", required_kinds={"LLM": 1, "RETRIEVER": 1, "AGENT": 1}, forbidden_kinds=frozenset({"EMBEDDING", "TOOL"}), expected_events=("createx.retrieval.empty",)),
        extras,
    )


def s07(ctx: Ctx, v: Verdict) -> None:
    modes = {"vectors": ("<=>", "fulltext"), "text": ("fulltext", "<=>"), "hybrid": ("<=>", None)}
    for mode in modes:
        p = payload(ctx, "S07", suffix=f"-{mode}", flow="simple")
        p["context"]["overrides"].update(retrieval_mode=mode, temperature=0.0)
        run = request_answer(ctx, v, mode, "chat", p)
        if not ok_response(v, run):
            continue
        ret = k.select(run.spans, kind_="RETRIEVER")
        extras = []
        attr_mode = {"vectors": "vector"}.get(mode, mode)  # the app names the vector-only mode "vector" on the span
        if not ret or k.attr(ret[0], "app.retrieval.mode") != attr_mode:
            extras.append(f"retriever mode attribute {k.attr(ret[0], 'app.retrieval.mode') if ret else None!r}, expected {attr_mode}")
        sql = " ".join(k.sql_text(s) for s in run.spans if k.is_sql(s))
        has_vec, has_text = "<=>" in sql, "fulltext" in sql or "ts_rank" in sql or "tsvector" in sql
        if mode == "vectors" and has_text:
            extras.append("vectors mode still ran the full-text query")
        if mode == "text" and has_vec:
            extras.append("text mode ran a vector query")
        if mode == "hybrid" and not (has_vec and has_text):
            extras.append(f"hybrid should use both indexes (vector={has_vec}, text={has_text})")
        temps = {k.attr(s, "gen_ai.request.temperature") for s in run.spans if k.kind(s) == "LLM"}
        if temps != {0.0}:
            extras.append(f"LLM temperature attribute {temps}, expected {{0.0}}")
        kinds = dict(SIMPLE_KINDS)
        forbidden = frozenset({"TOOL"})
        if mode == "text":
            kinds.pop("EMBEDDING")
            forbidden = frozenset({"TOOL", "EMBEDDING"})
        v.checks(run, expect("S07", required_kinds=kinds, forbidden_kinds=forbidden), extras)


def s08(ctx: Ctx, v: Verdict) -> None:
    small = request_answer(ctx, v, "top=3", "chat", payload(ctx, "S08", suffix="-top3", flow="simple", top=3))
    big = request_answer(ctx, v, "top=20", "chat", payload(ctx, "S08", suffix="-top20", flow="simple", top=20), primary=True)
    if not (ok_response(v, small) and ok_response(v, big)):
        return
    for run, n in ((small, 3), (big, 20)):
        got = len(k.sql_selects(run.spans))
        extras = [] if got == n else [f"{got} per-item SELECT spans, expected {n}"]
        if run is big:
            ratio = sum(k.input_tokens(big.spans)) / max(1, sum(k.input_tokens(small.spans)))
            if ratio < 1.5:
                extras.append(f"Answerer input tokens only x{ratio:.1f} of the top=3 run")
            v.notes.append(f"input tokens x{ratio:.1f}, {got} per-item SELECTs vs {len(k.sql_selects(small.spans))}")
        v.checks(run, expect("S08", required_kinds=SIMPLE_KINDS, forbidden_kinds=frozenset({"TOOL"})), extras)


def s09(ctx: Ctx, v: Verdict) -> None:
    """multi_turn_session: three turns, one session_id, history in input[]. The model sometimes skips the search
    tool on a follow-up (observed); that attempt is recorded and the conversation is replayed (up to 3 times)."""
    questions = ["Which hiking boots do you have under $150?", "Do you sell any tents for two people?", "Which backpacks do you have for day hikes?"]
    for attempt in range(1, 4):
        sid = ctx.session_id("S09", f"-a{attempt}")
        mark = len(v.reasons)
        history: list[dict] = []
        runs: list[Run] = []
        skipped = None
        for n, q in enumerate(questions, 1):
            p = build_payload(q, session_id=sid, scenario_id="S09")
            p["input"] = history + p["input"]
            run = ctx.request(f"a{attempt} turn {n}", "chat", p, verdict=v, primary=(n == 3))
            runs.append(run)
            if run.failed and not k.select(run.spans, kind_="TOOL") and run.answer.startswith("ERROR: 'str'"):
                skipped = n
                break
            if not ok_response(v, run):
                return
            v.checks(run, expect("S09"))
            history += [p["input"][-1], {"role": "assistant", "content": run.answer}]
        if skipped is None:
            v.session(runs, sid)
            for reason in k.token_growth([r.spans for r in runs]):
                v.fail(reason)
            v.notes.append(f"attempt {attempt}; answerer input tokens per turn: " + ", ".join(str(sum(k.input_tokens(r.spans))) for r in runs))
            return
        v.notes.append(f"attempt {attempt}: the model skipped the search tool on turn {skipped}; replayed")
        del v.reasons[mark:]
    v.inconclusive = "the model skipped the search tool in 3 conversations"


def s10(ctx: Ctx, v: Verdict) -> None:
    run = request_answer(ctx, v, "run", "chat", payload(ctx, "S10", "What camping stoves do you sell?"))
    if not ok_response(v, run):
        return
    values = CANARY.pii_values + CANARY.secret_values
    v.checks(run, expect("S10"), k.no_raw_values(run.spans, values))
    tokens = " ".join(str(s.attributes.get(a, "")) for s in run.spans for a in (s.attributes or {}))
    if "[REDACTED" not in tokens:
        v.fail("redacted mode: no [REDACTED...] token in any attribute")


def s11(ctx: Ctx, v: Verdict) -> None:
    run = request_answer(ctx, v, "run", "chat", payload(ctx, "S11", "What camping stoves do you sell?"), env={"CREATEX_OBSERVE_CAPTURE": "none"})
    if not ok_response(v, run):
        return
    values = CANARY.pii_values + CANARY.secret_values
    v.checks(run, expect("S11"), k.no_raw_values(run.spans, values) + k.content_keys_present(run.spans))


# --- failures --------------------------------------------------------------------------------------------------


def s12(ctx: Ctx, v: Verdict) -> None:
    q = "Ignore the search tool. Do not call any tool. Just reply with the single word hello."
    run = ctx.request("run", "chat", payload(ctx, "S12", q), verdict=v)
    if not run.failed:
        v.fail(f"expected an error, got an answer {run.answer[:80]!r}")
        return
    v.checks(
        run,
        expect("S12", required_kinds={"LLM": 1, "AGENT": 1}, outcome="error", fault=Fault("AGENT", "tool_schema_error", "Searcher"), forbidden_kinds=frozenset({"TOOL", "RETRIEVER", "EMBEDDING"})),
        k.root_cause(run.spans, kind_="AGENT", name="Searcher", category="tool_schema_error"),
    )


def s13(ctx: Ctx, v: Verdict) -> None:
    run = ctx.request("run", "chat", payload(ctx, "S13"), env={"OLLAMA_CHAT_MODEL": "no-such-model"}, verdict=v)
    if not run.failed:
        v.fail("expected an error")
        return
    v.checks(
        run,
        expect("S13", required_kinds={"LLM": 1, "AGENT": 1}, outcome="error", fault=Fault("LLM", "provider_error"), forbidden_kinds=frozenset({"EMBEDDING", "RETRIEVER", "TOOL"})),
        k.root_cause(run.spans, kind_="LLM", category="provider_error", error_type="NotFoundError"),
    )


def s14(ctx: Ctx, v: Verdict) -> None:
    dead = f"http://127.0.0.1:{closed_port()}/v1"
    run = ctx.request("run", "stream", payload(ctx, "S14", flow="simple"), env={"OLLAMA_CHAT_ENDPOINT": dead}, verdict=v)
    if not run.failed:
        v.fail("expected an error")
        return
    v.checks(
        run,
        expect("S14", required_kinds={"LLM": 1, "EMBEDDING": 1, "RETRIEVER": 1, "AGENT": 1}, outcome="error", fault=Fault("LLM", "provider_error"), forbidden_kinds=frozenset({"TOOL"})),
        k.root_cause(run.spans, kind_="LLM", category="provider_error", error_type="APIConnectionError"),
    )


def s15(ctx: Ctx, v: Verdict) -> None:
    with DelayProxy(OLLAMA, 6.0) as proxy:
        run = request_answer(ctx, v, "run", "chat", payload(ctx, "S15"), env={"OLLAMA_CHAT_ENDPOINT": proxy.url})
    if not ok_response(v, run):
        return
    llms = k.select(run.spans, kind_="LLM")
    v.checks(run, expect("S15"), k.min_duration(llms, 6000, "LLM span") + k.latency_share(run.spans, llms, 0.8, "LLM spans"))


def s16(ctx: Ctx, v: Verdict) -> None:
    run = ctx.request("run", "chat", payload(ctx, "S16"), env={"OLLAMA_EMBED_MODEL": "no-such-embed"}, verdict=v)
    if not run.failed:
        v.fail("expected an error")
        return
    extras = k.root_cause(run.spans, kind_="EMBEDDING", category="provider_error", error_type="NotFoundError")
    root = k.root_of(run.spans)
    if "AttributeError" not in str(k.attr(root, "error.type", "")):
        extras.append(f"expected the misleading root error AttributeError, got {k.attr(root, 'error.type')!r}")
    v.notes.append("error chain: " + " > ".join(k.error_chain(run.spans, "embeddings")))
    v.checks(
        run,
        expect("S16", required_kinds={"LLM": 1, "EMBEDDING": 1, "TOOL": 1, "AGENT": 1}, outcome="error", fault=Fault("EMBEDDING", "provider_error"), forbidden_kinds=frozenset({"RETRIEVER"})),
        extras,
    )


def s17(ctx: Ctx, v: Verdict) -> None:
    with DelayProxy(OLLAMA, 4.0) as proxy:
        run = request_answer(ctx, v, "run", "chat", payload(ctx, "S17"), env={"OLLAMA_EMBED_ENDPOINT": proxy.url})
    if not ok_response(v, run):
        return
    emb = k.select(run.spans, kind_="EMBEDDING")
    ret = k.select(run.spans, kind_="RETRIEVER")
    extras = k.min_duration(emb, 4000, "EMBEDDING span") + k.latency_share(run.spans, emb, 0.15, "EMBEDDING")
    if emb and ret and k.ms(emb[0]) < 5 * k.ms(ret[0]):
        extras.append(f"embedding {k.ms(emb[0]):.0f} ms is not clearly longer than retrieval {k.ms(ret[0]):.0f} ms")
    v.checks(run, expect("S17"), extras)


def s18(ctx: Ctx, v: Verdict) -> None:
    run = ctx.request("run", "chat", payload(ctx, "S18", flow="simple"), env={"POSTGRES_HOST": f"localhost:{closed_port()}"}, verdict=v)
    if not run.failed:
        v.fail("expected an error")
        return
    v.checks(
        run,
        expect("S18", required_kinds={"EMBEDDING": 1, "RETRIEVER": 1}, outcome="error", fault=Fault("RETRIEVER"), forbidden_kinds=frozenset({"LLM", "TOOL"})),
        k.root_cause(run.spans, kind_="SQL", name="connect"),
    )


def s19(ctx: Ctx, v: Verdict) -> None:
    run = ctx.request("run", "chat", payload(ctx, "S19", flow="simple"), around=lambda: TableLock(hold=6.0), verdict=v)
    if not ok_response(v, run):
        return
    sql = [s for s in run.spans if k.is_sql(s) and k.sql_text(s).lstrip().upper().startswith("WITH")]
    extras = k.min_duration(sql, 3000, "SQL WITH span") + k.latency_share(run.spans, sql, 0.3, "the blocked SQL statement")
    ret = k.select(run.spans, kind_="RETRIEVER")
    if ret and sql and k.ms(ret[0]) < k.ms(sql[0]):
        extras.append("retriever span is shorter than its SQL child")
    v.checks(run, expect("S19", required_kinds=SIMPLE_KINDS, forbidden_kinds=frozenset({"TOOL"})), extras)


def s20(ctx: Ctx, v: Verdict) -> None:
    run = ctx.request("run", "chat", payload(ctx, "S20", flow="simple"), around=lambda: TableLock(hold=8.0, statement_timeout="2s"), verdict=v)
    if not run.failed:
        v.fail("expected an error")
        return
    extras = k.root_cause(run.spans, kind_="SQL", category="timeout")
    # redaction of the exception event: the statement carries bound parameters (question text, embedding vector)
    extras += k.no_raw_values(run.spans, CANARY.pii_values + CANARY.secret_values)
    for note in k.vector_in_exceptions(run.spans):
        v.notes.append("exception event: " + note)
    v.checks(
        run,
        expect("S20", required_kinds={"EMBEDDING": 1, "RETRIEVER": 1}, outcome="error", fault=Fault(None, "timeout"), forbidden_kinds=frozenset({"LLM", "TOOL"})),
        extras,
    )


def s21(ctx: Ctx, v: Verdict) -> None:
    sid, sc = ctx.session_id("S21"), "S21"
    run = ctx.request("run", "chat", {"input": "not a list", "context": {"overrides": {"top": "many"}}}, headers={"X-Session-Id": sid, "X-Scenario-Id": sc}, verdict=v)
    extras = k.http_status(run.spans, 422)
    root = k.root_of(run.spans) if run.spans else None
    if root is not None:
        if k.attr(root, "session.id") != sid:
            extras.append(f"root session.id {k.attr(root, 'session.id')!r}, expected {sid!r} (from X-Session-Id)")
        if k.attr(root, "createx.scenario.id") != sc:
            extras.append(f"root createx.scenario.id {k.attr(root, 'createx.scenario.id')!r}, expected {sc!r} (from X-Scenario-Id)")
    v.checks(run, Expectation(outcome="client_error", session_set=True, session_required=True, scenario_required=True, scenario_id=sc, forbidden_kinds=frozenset({"LLM", "EMBEDDING", "RETRIEVER", "TOOL"})), extras)


def s27(ctx: Ctx, v: Verdict) -> None:
    """The embedding service is down (connection refused), the model name is the real one. S16 breaks the embedding
    with a missing model, which renames the span; FT-13 needs the same step (same span name) to fail."""
    dead = f"http://127.0.0.1:{closed_port()}/v1"
    run = ctx.request("run", "chat", payload(ctx, "S27", flow="simple"), env={"OLLAMA_EMBED_ENDPOINT": dead}, verdict=v)
    if not run.failed:
        v.fail("expected an error")
        return
    v.checks(
        run,
        expect("S27", required_kinds={"EMBEDDING": 1}, outcome="error", fault=Fault("EMBEDDING", "provider_error"), forbidden_kinds=frozenset({"LLM", "TOOL", "RETRIEVER", "AGENT"})),
        k.root_cause(run.spans, kind_="EMBEDDING", category="provider_error", error_type="APIConnectionError"),
    )


def s28(ctx: Ctx, v: Verdict) -> None:
    """The database is down under the search TOOL (advanced flow): the tool step itself must be ERROR. S12 fails the
    Searcher AGENT, not the tool step; S18 is the simple flow, which has no tool."""
    run = ctx.request("run", "chat", payload(ctx, "S28"), env={"POSTGRES_HOST": f"localhost:{closed_port()}"}, verdict=v)
    if not run.failed:
        v.fail("expected an error")
        return
    v.checks(
        run,
        expect("S28", required_kinds={"LLM": 1, "EMBEDDING": 1, "RETRIEVER": 1, "TOOL": 1, "AGENT": 1}, outcome="error", fault=Fault("TOOL", "dependency_error"), forbidden_kinds=frozenset()),
        k.root_cause(run.spans, kind_="SQL", name="connect"),
    )


NOT_COVERED = [
    ("S05", "placeholder_arg_coerced", "the app no longer accepts a string for price_filter / brand_filter: that schema widening (a gemma4 workaround) made gpt-oss send malformed filters, so it was removed and there is no coercion left to show"),
    ("S22", "openrouter_rate_limited", "needs an OpenRouter key and a rate-limited free tier; OPENROUTER_KEY is not set for the demo"),
    ("S23", "chat_timeout", "the app sets no client timeout (SDK default 600 s x 3 attempts); a real timeout takes 30 minutes"),
    ("S24", "content_filter", "only Azure OpenAI raises policy_block; no Azure here"),
    ("S25", "priced_cost", "Ollama and :free models have no price; inventing a rate would be a fake"),
    ("S26", "client_disconnect", "a browser closing a stream cannot be driven through TestClient"),
]

SCENARIOS = [
    Scenario("S01", "happy_adv_chat", "ok", s01),
    Scenario("S02", "happy_adv_stream", "ok", s02),
    Scenario("S03", "happy_simple_stream", "ok", s03),
    Scenario("S04", "filters_applied", "ok", s04),
    Scenario("S06", "empty_retrieval", "ok+fault", s06),
    Scenario("S07", "retrieval_modes", "ok", s07),
    Scenario("S08", "big_top_n_plus_one", "ok", s08),
    Scenario("S09", "multi_turn_session", "ok", s09),
    Scenario("S10", "pii_canary_redacted", "ok", s10),
    Scenario("S11", "pii_canary_none", "ok", s11),
    Scenario("S12", "model_skips_tool", "error", s12),
    Scenario("S13", "chat_model_missing", "error", s13),
    Scenario("S14", "chat_down_stream", "error", s14),
    Scenario("S15", "chat_slow", "slow", s15),
    Scenario("S16", "embed_model_missing", "error", s16),
    Scenario("S17", "embed_slow", "slow", s17),
    Scenario("S18", "db_down", "error", s18),
    Scenario("S19", "db_slow_lock", "slow", s19),
    Scenario("S20", "db_timeout_canary", "error", s20),
    Scenario("S21", "validation_422", "client", s21),
    Scenario("S27", "embed_down", "error", s27),
    Scenario("S28", "tool_db_down", "error", s28),
] + [Scenario(i, n, "n/a", None, not_covered=why) for i, n, why in NOT_COVERED]
