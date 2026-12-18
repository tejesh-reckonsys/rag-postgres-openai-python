"""Runner plumbing: real requests through the real app, capture plus export, verdicts, known-gap allowlist."""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, ContextManager, Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "demo"))

import conformance_check as cc  # noqa: E402  (loads .env, sets TELEMETRY_BACKEND=createx and capture=redacted)
import createx_observe as cx  # noqa: E402
from createx_observe.conformance import Expectation, capture_spans, check_session, run_checks  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter  # noqa: E402
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult  # noqa: E402

from fastapi_app import observability  # noqa: E402
from faults import env_override  # noqa: E402

CANARY = cc.CANARY
build_payload = cc.build_payload
span_tree = cc.span_tree
canary_text = cc.canary_text


class Tee(SpanExporter):
    """Send every span to the in-memory capture (for the checks) and to the collector (for the viewers).

    createx-observe's ``init(exporter=...)`` replaces the OTLP exporter, so capture alone would export nothing
    (INTEGRATION_NOTES.md F-15).
    """

    def __init__(self, capture: SpanExporter, otlp: Optional[SpanExporter]):
        self.capture, self.otlp = capture, otlp

    def export(self, spans):
        result = self.capture.export(spans)
        if self.otlp is not None:
            try:
                self.otlp.export(spans)
            except Exception:  # noqa: BLE001  (a collector problem must not hide a scenario result)
                pass
        return result

    def shutdown(self):
        self.capture.shutdown()
        if self.otlp is not None:
            self.otlp.shutdown()

    def force_flush(self, timeout_millis: int = 30000):
        return True


@dataclass
class Run:
    label: str
    endpoint: str
    status_code: int
    body: str
    seconds: float
    spans: list
    payload: Any = None
    scenario: str = ""  # set by the runner (Ctx.current), used to pick the failure run of an FT-13 requirement

    @property
    def trace_id(self) -> str:
        ids = {s.get_span_context().trace_id for s in self.spans}
        return f"{sorted(ids)[0]:032x}" if ids else "-"

    @property
    def answer(self) -> str:
        try:
            if self.endpoint == "stream":
                text, error = [], None
                for line in self.body.splitlines():
                    data = json.loads(line)
                    if data.get("delta"):
                        text.append(data["delta"])
                    if data.get("error"):
                        error = data["error"]
                return "".join(text) if error is None else f"ERROR: {error}"
            data = json.loads(self.body)
            if isinstance(data, dict) and "detail" in data:
                return f"HTTP {self.status_code}: validation error"
            return data.get("output_text") or f"ERROR: {data.get('error')}"
        except Exception:  # noqa: BLE001
            return f"ERROR: unreadable body {self.body[:80]!r}"

    @property
    def failed(self) -> bool:
        return self.answer.startswith("ERROR")


@dataclass(frozen=True)
class Gap:
    """A documented library limit that makes one check fail for a known reason (never a silent pass)."""

    check: str  # FT-07
    pattern: str  # regex that must match the failure reason
    finding: str  # INTEGRATION_NOTES.md finding id
    note: str = ""


@dataclass
class Verdict:
    scenario: str
    gaps_allowed: Sequence[Gap] = ()
    reasons: list[str] = field(default_factory=list)
    gaps_seen: list[str] = field(default_factory=list)
    traces: list[tuple[str, str, int]] = field(default_factory=list)  # (label, trace id, span count)
    primary: Optional[str] = None
    inconclusive: Optional[str] = None
    notes: list[str] = field(default_factory=list)
    seconds: float = 0.0

    def fail(self, reason: str) -> None:
        self.reasons.append(reason)

    def add_run(self, run: Run, primary: bool = False) -> None:
        self.traces.append((run.label, run.trace_id, len(run.spans)))
        if primary or self.primary is None:
            self.primary = run.trace_id

    def checks(self, run: Run, expectation: Expectation, extras: Sequence[str] = ()) -> None:
        report = run_checks(run.spans, expectation)
        for result in report.failures:
            for reason in result.reasons or ("failed",):
                gap = next((g for g in self.gaps_allowed if g.check == result.id and re.search(g.pattern, reason, re.S)), None)
                if gap:
                    tag = f"known-gap {gap.finding}: {result.id} ({gap.note or reason[:70]})"
                    if tag not in self.gaps_seen:
                        self.gaps_seen.append(tag)
                else:
                    self.fail(f"[{run.label}] {result.id}: {reason}")
        for extra in extras:
            self.fail(f"[{run.label}] {extra}")

    def session(self, runs: Sequence[Run], session_id: str) -> None:
        res = check_session([r.spans for r in runs], session_id)
        if not res.passed:
            for reason in res.reasons:
                self.fail(f"FT-12: {reason}")

    @property
    def status(self) -> str:
        if self.reasons:
            return "FAIL"
        if self.inconclusive:
            return "INCONCLUSIVE"
        return "PASS"


class Ctx:
    """One runner invocation: the run tag, the OTLP target, every run made (for the viewer check)."""

    def __init__(self, tag: str, export: bool = True, tree: bool = False):
        self.tag = tag
        self.export = export
        self.tree = tree
        self.endpoint = (os.environ.get("CREATEX_OBSERVE_ENDPOINT") or "http://127.0.0.1:14318").rstrip("/")
        self.all_runs: list[Run] = []
        self.current = ""  # id of the scenario being run (set by the runner)

    def session_id(self, scenario: str, suffix: str = "") -> str:
        return f"demo-{self.tag}-{scenario}{suffix}"

    def request(
        self,
        label: str,
        endpoint: str,
        payload: Any,
        *,
        env: Optional[dict[str, Optional[str]]] = None,
        around: Optional[Callable[[], ContextManager]] = None,
        headers: Optional[dict[str, str]] = None,
        verdict: Optional[Verdict] = None,
        primary: bool = False,
    ) -> Run:
        """One real request: fresh app (telemetry init, lifespan), optional fault env, post, flush, shutdown."""
        path = {"chat": "/chat", "stream": "/chat/stream"}[endpoint]
        holder: dict[str, Any] = {}

        def install(capture: SpanExporter) -> None:
            otlp = OTLPSpanExporter(endpoint=f"{self.endpoint}/v1/traces") if self.export else None
            observability.setup_observability(exporter=Tee(capture, otlp))

        with contextlib.ExitStack() as stack:
            stack.enter_context(env_override(env or {}))
            with capture_spans(install, cx.shutdown) as cap:
                app = cc.create_app(testing=True)
                with TestClient(app, raise_server_exceptions=False) as client:
                    with contextlib.ExitStack() as inner:
                        if around is not None:
                            inner.enter_context(around())
                        start = time.perf_counter()
                        response = client.post(
                            path, json=payload, headers={"Authorization": CANARY.bearer_header, **(headers or {})}
                        )
                        holder["seconds"] = time.perf_counter() - start
                        holder["response"] = response
        response = holder["response"]
        run = Run(label, endpoint, response.status_code, response.text, holder["seconds"], cap.spans, payload, self.current)
        self.all_runs.append(run)
        if verdict is not None:
            verdict.add_run(run, primary)
        if self.tree:
            print(f"    --- {label} {run.trace_id} HTTP {run.status_code} {run.seconds:.1f}s")
            print("\n".join("    " + line for line in span_tree(run.spans).splitlines()))
        return run
