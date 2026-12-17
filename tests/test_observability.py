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
