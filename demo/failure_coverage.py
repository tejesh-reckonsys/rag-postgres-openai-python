"""FT-13 failure coverage for the demo: which failure of which step is shown by which scenario.

The library lists the failures a happy run implies (``required_failures``) and judges captured failure runs
(``check_failure_coverage``). It injects nothing: the scenarios in scenarios.py break the real dependencies
(faults.py) and this module maps each requirement to the scenario that did it.
"""

from __future__ import annotations

from typing import Optional

from createx_observe.conformance import FailureCoverage, Override, check_failure_coverage, required_failures

# The step kinds this app has (read from the code, INTEGRATION_NOTES.md "Instrumentation decisions"):
#   EMBEDDING  query embedding (auto-instrumented OpenAI call)     LLM   chat completions (auto-instrumented)
#   RETRIEVER  step("retrieval", "postgres_items")                 TOOL  step("tool", "search_database")
#   AGENT      step("agent", Searcher | Answerer)                  (container: failures come from its children)
# Not present: RERANKER (no reranking), GUARDRAIL (no content filter of its own).
DECLARED_KINDS = {"LLM", "EMBEDDING", "RETRIEVER", "TOOL", "AGENT"}

# requirement id (from required_failures on the S01 trace) -> the scenario whose run broke that step.
HAPPY = "S01"
MAPPING: dict[str, str] = {
    "LLM:chat gpt-oss:20b": "S14",  # chat endpoint refuses connections (S13 renames the span: a missing model)
    "EMBEDDING:embeddings nomic-embed-text": "S27",  # embed endpoint refuses connections (S16 renames the span)
    "RETRIEVER:retrieval postgres_items": "S18",  # database down (S20 is the statement timeout variant)
    "TOOL:execute_tool search_database": "S28",  # database down under the tool (advanced flow)
    "request.invalid": "S21",  # 422 on a malformed body
}

# The app handles none of these failures: it answers HTTP 200 with {"error": ...} but the root span is marked failed
# (observability.record_request_error), so each one is visible as an error, not recovered. No record_fallback or
# retry exists in the app code, so no Override is declared. Add one here only for a real recovery path.
OVERRIDES: tuple[Override, ...] = ()
SKIPS: dict[str, str] = {}

COVERAGE_SCENARIOS = (HAPPY, *sorted(set(MAPPING.values())))


def build(runs_by_scenario: dict[str, list]) -> Optional[FailureCoverage]:
    """FT-13 from the runs of one runner invocation (``Ctx.all_runs`` grouped by scenario id).

    The happy run is the last S01 run; a failure run is the last run of the mapped scenario. A requirement whose
    scenario was not run gets no failure run and is reported ``missing``. ``None`` when S01 was not run.
    """
    happy = runs_by_scenario.get(HAPPY)
    if not happy:
        return None
    happy_spans = happy[-1].spans
    failures = {rid: runs_by_scenario[sc][-1].spans for rid, sc in MAPPING.items() if runs_by_scenario.get(sc)}
    return check_failure_coverage(happy_spans, failures, declared_kinds=DECLARED_KINDS, overrides=OVERRIDES, skips=SKIPS)


def mapping_problems(happy_spans) -> list[str]:
    """Requirements that have no scenario mapped (a new traced step appeared) and mapped ids that are not requirements."""
    ids = {r.id for r in required_failures(happy_spans, DECLARED_KINDS)}
    return [f"requirement {i} has no scenario mapped" for i in sorted(ids - set(MAPPING) - set(SKIPS))] + [
        f"mapped id {i} is not a requirement" for i in sorted(set(MAPPING) - ids)
    ]
