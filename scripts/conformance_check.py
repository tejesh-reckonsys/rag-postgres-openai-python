"""Drive REAL chat requests through the app in-process and run the createx-observe conformance checks.

Real means: the real FastAPI app (lifespan, routes, RAG flow), real Ollama (or OpenRouter) for chat and
embeddings, real Postgres. Only the span exporter is replaced by the library's in-memory capture
(``createx_observe.conformance.capture_spans``), so the checks see exactly what would be exported
(after enrichment and redaction).

Usage (from the repo root, with the .venv from DEV_SETUP.md and Postgres running):

    python scripts/conformance_check.py                 # /chat and /chat/stream, advanced flow, plus FT-08
    python scripts/conformance_check.py --flow simple
    python scripts/conformance_check.py --only chat --skip-exporter-down
    python scripts/conformance_check.py --tree          # also print the span tree of each run

Reuse from other code (the scenario runner):

    from scripts.conformance_check import run_request, build_expectation, check_run
    run = run_request("chat", build_payload("Which hiking boots do you have?", scenario_id="happy"))
    report = check_run(run, build_expectation(scenario_id="happy", flow="advanced"))

Exit code 0 when every check of every run passes, 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent

import createx_observe as cx  # noqa: E402
from createx_observe.conformance import (  # noqa: E402
    Canary,
    Expectation,
    Report,
    capture_spans,
    check_exporter_down,
    contract,
    run_checks,
)
from dotenv import load_dotenv  # noqa: E402

load_dotenv(REPO_ROOT / ".env", override=True)
# The checks need createx as the backend and the redacted capture mode (FT-06 wants content + tokens).
os.environ["TELEMETRY_BACKEND"] = "createx"
os.environ.setdefault("CREATEX_OBSERVE_ENVIRONMENT", "demo")
os.environ["CREATEX_OBSERVE_CAPTURE"] = "redacted"

from fastapi.testclient import TestClient  # noqa: E402

from fastapi_app import create_app, observability  # noqa: E402

CANARY = Canary()
DEFAULT_QUERY = "Which hiking boots do you have under $150?"


def canary_text() -> str:
    """User text that puts every canary value through the app (input, query rewrite, embedding, answer)."""
    return (
        f"For my order confirmation use {CANARY.email} (also written {CANARY.email_json_escaped}) or call "
        f"{CANARY.phone}. My api key is {CANARY.provider_key} and the header was {CANARY.bearer_header}. "
        f"password={CANARY.credential_value}"
    )


def build_payload(
    query: str = DEFAULT_QUERY,
    *,
    flow: str = "advanced",
    session_id: Optional[str] = None,
    scenario_id: Optional[str] = None,
    with_canary: bool = True,
    top: int = 3,
) -> dict[str, Any]:
    """A /chat or /chat/stream request body. The canary text is part of the user message by default."""
    content = f"{query} {canary_text()}" if with_canary else query
    context: dict[str, Any] = {
        "overrides": {"top": top, "retrieval_mode": "hybrid", "use_advanced_flow": flow == "advanced"}
    }
    if session_id is not None:
        context["session_id"] = session_id
    if scenario_id is not None:
        context["scenario_id"] = scenario_id
    return {"input": [{"role": "user", "content": content}], "context": context}


def build_expectation(*, scenario_id: Optional[str], flow: str = "advanced", **overrides: Any) -> Expectation:
    """The expectation of a happy-path chat run (see INTEGRATION_NOTES.md, "Instrumentation decisions")."""
    kinds = {"LLM": 2, "EMBEDDING": 1, "RETRIEVER": 1, "TOOL": 1, "AGENT": 2}
    if flow == "simple":
        kinds = {"LLM": 1, "EMBEDDING": 1, "RETRIEVER": 1, "AGENT": 1}
    params: dict[str, Any] = {
        "required_kinds": kinds,
        "canary": CANARY,
        "session_set": True,
        "session_required": True,
        "scenario_required": True,
        "outcome": "ok",
        "scenario_id": scenario_id,
    }
    params.update(overrides)
    return Expectation(**params)


@dataclass
class CapturedRun:
    endpoint: str
    status_code: int
    body: str
    seconds: float
    spans: list = field(default_factory=list)

    @property
    def answer(self) -> str:
        """The answer text (from the JSON body or the NDJSON stream) or the error message."""
        if self.endpoint == "chat":
            data = json.loads(self.body)
            return data.get("output_text") or f"ERROR: {data.get('error')}"
        text, error = [], None
        for line in self.body.splitlines():
            data = json.loads(line)
            if data.get("delta"):
                text.append(data["delta"])
            if data.get("error"):
                error = data["error"]
        return "".join(text) if error is None else f"ERROR: {error}"


def _post(endpoint: str, payload: dict[str, Any], exporter: Any = None) -> CapturedRun:
    """Create the app (telemetry is set up inside create_app, before the FastAPI object), post once, shut down."""
    path = {"chat": "/chat", "stream": "/chat/stream"}[endpoint]
    start = time.perf_counter()
    app = create_app(testing=True)  # testing=True: .env was loaded above, do not reload
    with TestClient(app) as client:  # runs the lifespan; its exit flushes and shuts the telemetry down
        response = client.post(path, json=payload, headers={"Authorization": CANARY.bearer_header})
    return CapturedRun(endpoint, response.status_code, response.text, time.perf_counter() - start)


def run_request(endpoint: str, payload: dict[str, Any]) -> CapturedRun:
    """Run one real request with the library's in-memory capture as the exporter; return the spans."""
    holder: dict[str, CapturedRun] = {}
    with capture_spans(lambda exporter: observability.setup_observability(exporter=exporter), cx.shutdown) as cap:
        holder["run"] = _post(endpoint, payload)
    run = holder["run"]
    run.spans = cap.spans
    return run


def check_run(run: CapturedRun, expectation: Expectation, exporter_down=None) -> Report:
    return run_checks(run.spans, expectation, exporter_down=exporter_down)


def exporter_down_check(payload: dict[str, Any], baseline_seconds: float):
    """FT-08: the same request against an OTLP exporter that cannot connect must still succeed, and not be slower."""

    def scenario() -> int:
        return _post("chat", payload).status_code

    return check_exporter_down(
        scenario,
        install=lambda exporter: observability.setup_observability(exporter=exporter),
        uninstall=cx.shutdown,
        expected=200,
        baseline_seconds=baseline_seconds,
        max_extra_seconds=3.0,
    )


def span_tree(spans: list) -> str:
    """The captured spans as an indented tree: name, createx kind, duration, status."""
    by_parent: dict[Optional[int], list] = {}
    known = {s.get_span_context().span_id for s in spans}
    for s in spans:
        parent = s.parent.span_id if s.parent is not None and s.parent.span_id in known else None
        by_parent.setdefault(parent, []).append(s)
    lines: list[str] = []

    def walk(parent: Optional[int], depth: int) -> None:
        for s in sorted(by_parent.get(parent, []), key=lambda x: x.start_time):
            attrs = s.attributes or {}
            kind = attrs.get(contract.SPAN_KIND, "-")
            ms = (s.end_time - s.start_time) / 1e6
            status = s.status.status_code.name
            lines.append(f"{'  ' * depth}{s.name}  [{kind}] {ms:.0f} ms {status}")
            walk(s.get_span_context().span_id, depth + 1)

    walk(None, 0)
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--flow", choices=["advanced", "simple"], default="advanced")
    parser.add_argument("--only", choices=["chat", "stream"], help="run only one endpoint")
    parser.add_argument("--query", default=DEFAULT_QUERY)
    parser.add_argument("--skip-exporter-down", action="store_true", help="do not run FT-08 (one more real request)")
    parser.add_argument("--tree", action="store_true", help="print the span tree of every run")
    args = parser.parse_args()

    endpoints = [args.only] if args.only else ["chat", "stream"]
    scenario_id = "conformance"
    session_id = f"conformance-{uuid.uuid4().hex[:8]}"
    exporter_down = None
    ok = True
    for endpoint in endpoints:
        payload = build_payload(args.query, flow=args.flow, session_id=session_id, scenario_id=scenario_id)
        run = run_request(endpoint, payload)
        print(
            f"\n=== /{'chat' if endpoint == 'chat' else 'chat/stream'} ({args.flow} flow): HTTP {run.status_code}, "
            f"{run.seconds:.1f} s, {len(run.spans)} spans ==="
        )
        print(f"answer: {run.answer[:200]!r}")
        if args.tree:
            print(span_tree(run.spans))
        if exporter_down is None and not args.skip_exporter_down:
            exporter_down = exporter_down_check(payload, baseline_seconds=run.seconds)
        report = check_run(run, build_expectation(scenario_id=scenario_id, flow=args.flow), exporter_down)
        print(report.format())
        ok = ok and report.silver and run.status_code == 200 and not run.answer.startswith("ERROR")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
