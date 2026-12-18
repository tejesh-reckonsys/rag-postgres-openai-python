import httpx
import openai
import pytest

from fastapi_app import observability


def test_backend_selection(monkeypatch):
    monkeypatch.delenv("TELEMETRY_BACKEND", raising=False)
    monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
    expected = "createx" if observability.cx is not None else "none"
    assert observability.backend() == expected
    monkeypatch.setenv("APPLICATIONINSIGHTS_CONNECTION_STRING", "InstrumentationKey=x")
    assert observability.backend() == ("createx" if observability.cx is not None else "azure")
    monkeypatch.setenv("TELEMETRY_BACKEND", "azure")
    assert observability.backend() == "azure"
    monkeypatch.setenv("TELEMETRY_BACKEND", "none")
    assert observability.backend() == "none"


def test_request_context_defaults():
    ctx = observability.request_context(None, "  ", use_advanced_flow=True, feature="chat")
    assert ctx.session_id.startswith("session-")
    assert ctx.scenario_id == observability.DEFAULT_SCENARIO_ID
    assert ctx.workflow_name == "rag_advanced"
    other = observability.request_context(None, None, use_advanced_flow=False, feature="chat")
    assert other.session_id != ctx.session_id and other.run_id != ctx.run_id
    assert other.workflow_name == "rag_simple"


def test_request_context_explicit():
    ctx = observability.request_context("s-1", "happy", use_advanced_flow=True, feature="chat_stream")
    assert (ctx.session_id, ctx.scenario_id, ctx.feature) == ("s-1", "happy", "chat_stream")


@pytest.mark.asyncio
async def test_noop_helpers_when_backend_none(monkeypatch):
    monkeypatch.setenv("TELEMETRY_BACKEND", "none")
    ctx = observability.request_context("s", "x", use_advanced_flow=True, feature="chat")
    with ctx.apply():
        with observability.step("tool", "t") as s:
            s.set_tool("t", arguments={"a": 1})
        async with observability.step("agent", "a") as s:
            s.set_output("x")

        @observability.step("agent", "decorated")
        async def decorated():
            return 1

        assert await decorated() == 1
        observability.set_root_io("in", "out")
        observability.record_request_error(ValueError("boom"))
    assert observability.setup_observability() is False


def test_error_category():
    request = httpx.Request("POST", "http://x")
    response = httpx.Response(429, request=request)
    assert observability.error_category(openai.RateLimitError("x", response=response, body=None)) == "rate_limited"
    assert observability.error_category(openai.APITimeoutError(request)) == "timeout"
    assert observability.error_category(openai.APIConnectionError(request=request)) == "provider_error"
    assert observability.error_category(ValueError("x")) == "unknown"


def test_demo_rates_price_local_model_spans(monkeypatch):
    cx = pytest.importorskip("createx_observe")
    from createx_observe.conformance import capture_spans
    from opentelemetry import trace

    monkeypatch.setenv("TELEMETRY_BACKEND", "createx")
    assert {r.model for r in observability.DEMO_RATES} == {"gemma4:e4b", "gpt-oss:20b", "nomic-embed-text"}
    with capture_spans(lambda exporter: observability.setup_observability(exporter=exporter), cx.shutdown) as cap:
        with trace.get_tracer("test").start_as_current_span("chat gemma4:e4b") as span:
            span.set_attribute("gen_ai.operation.name", "chat")
            span.set_attribute("gen_ai.provider.name", "openai")
            span.set_attribute("gen_ai.request.model", "gemma4:e4b")
            span.set_attribute("gen_ai.response.model", "gemma4:e4b")
            span.set_attribute("gen_ai.usage.input_tokens", 1000)
            span.set_attribute("gen_ai.usage.output_tokens", 500)
    chat = [s for s in cap.spans if s.name == "chat gemma4:e4b"]
    assert chat
    attrs = chat[0].attributes
    assert attrs["createx.cost.amount"] > 0
    assert str(attrs["createx.cost.rate_version"]).startswith("app-override@")


def test_request_context_header_precedence(monkeypatch):
    """Body wins over the X-* header values (library context), which win over generated values."""
    cx = pytest.importorskip("createx_observe")
    monkeypatch.setenv("TELEMETRY_BACKEND", "createx")
    with cx.context(session_id="hdr-s", scenario_id="hdr-sc", run_id="hdr-run"):
        ctx = observability.request_context(None, None, use_advanced_flow=True, feature="chat")
        assert (ctx.session_id, ctx.scenario_id, ctx.run_id) == ("hdr-s", "hdr-sc", "hdr-run")
        ctx = observability.request_context("body-s", " ", use_advanced_flow=True, feature="chat")
        assert (ctx.session_id, ctx.scenario_id, ctx.run_id) == ("body-s", "hdr-sc", "hdr-run")
        ctx = observability.request_context("body-s", "body-sc", use_advanced_flow=True, feature="chat")
        assert (ctx.session_id, ctx.scenario_id, ctx.run_id) == ("body-s", "body-sc", "hdr-run")
    # no header context: generated session, adhoc scenario, fresh run id
    ctx = observability.request_context(None, None, use_advanced_flow=True, feature="chat")
    assert ctx.session_id.startswith("session-") and ctx.scenario_id == "adhoc" and ctx.run_id


def test_header_middleware_sets_context_on_422(monkeypatch):
    """add_header_context: ids from the headers reach request_context; with no run header a run id is generated."""
    pytest.importorskip("createx_observe")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    monkeypatch.setenv("TELEMETRY_BACKEND", "createx")
    app = FastAPI()
    seen = {}

    @app.get("/x")
    def x():
        seen["ctx"] = observability.request_context(None, None, use_advanced_flow=True, feature="chat")
        return {}

    observability.add_header_context(app)
    client = TestClient(app)
    client.get("/x", headers={"X-Session-Id": "h-s", "X-Scenario-Id": "h-sc", "X-Run-Id": "h-run"})
    assert (seen["ctx"].session_id, seen["ctx"].scenario_id, seen["ctx"].run_id) == ("h-s", "h-sc", "h-run")
    client.get("/x")
    assert seen["ctx"].session_id.startswith("session-") and seen["ctx"].scenario_id == "adhoc"


def test_failure_coverage_mapping_is_consistent():
    """demo/failure_coverage.py: every requirement maps to a scenario that exists; the app declares its step kinds."""
    import re
    import sys
    from pathlib import Path

    demo = Path(__file__).resolve().parent.parent / "demo"
    sys.path.insert(0, str(demo))
    try:
        import failure_coverage as fc
    finally:
        sys.path.remove(str(demo))
    ids = set(re.findall(r'Scenario\("(S\d+)"', (demo / "scenarios.py").read_text()))
    assert set(fc.MAPPING.values()) <= ids and fc.HAPPY in ids
    assert {"LLM", "EMBEDDING", "RETRIEVER", "TOOL"} <= fc.DECLARED_KINDS
    # the request failure is a client error, every other requirement is a step failure
    assert fc.MAPPING["request.invalid"] == "S21"
    assert {k.split(":")[0] for k in fc.MAPPING if k != "request.invalid"} == {"LLM", "EMBEDDING", "RETRIEVER", "TOOL"}
    assert fc.build({}) is None  # no happy run: nothing to judge
