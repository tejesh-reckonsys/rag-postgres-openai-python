"""Observability wiring (createx-observe), optional.

The app works with or without the ``createx-observe`` package. When it is installed, this module
is the only place that touches it: ``setup_observability()`` calls ``init`` and the rest of the app
uses the small helpers below (``step``, ``request_context``, ``record_request_error``). When it is not
installed (for example in the Azure Docker image), every helper is a no-op and the legacy Azure Monitor
setup in ``fastapi_app/__init__.py`` stays in charge.

Which backend is active is decided by ``TELEMETRY_BACKEND``:

- ``createx``: createx-observe (default when the package is installed)
- ``azure``: the original Azure Monitor + OpenLLMetry setup (default when the package is missing and
  ``APPLICATIONINSIGHTS_CONNECTION_STRING`` is set)
- ``none``: no telemetry

See INTEGRATION_NOTES.md.
"""

from __future__ import annotations

import importlib.metadata
import logging
import os
import uuid
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Optional

from openai import APIConnectionError, APIError, APITimeoutError, RateLimitError

try:  # optional dependency, see DEV_SETUP.md
    import createx_observe as cx
except ImportError:  # pragma: no cover - exercised only in images without the library
    cx = None  # type: ignore[assignment]

logger = logging.getLogger("ragapp")

SERVICE_NAME = "rag-postgres-openai-python"
DEFAULT_ENVIRONMENT = "demo"
DEFAULT_CAPTURE = "redacted"
DEFAULT_SCENARIO_ID = "adhoc"

# Instrumentors enabled in init(). The library's "auto" now skips httpx itself (its client spans would duplicate the
# LLM and embedding spans); the explicit list is kept so the demo does not pick up other instrumentors.
INSTRUMENT = ["openai", "fastapi"]

# Illustrative prices (USD per million tokens) for the local Ollama models the demo runs, which have no public
# price, so spans would otherwise carry no ``createx.cost.*``. They are hosted-equivalent list prices, checked
# 2026-12-17. A real deployment on a priced API needs no override (genai-prices covers it). Keyed by model name
# only (no provider), so they match whatever provider the spans report.
DEMO_RATES = [
    # DeepInfra list price for Gemma 4 E4B
    cx.Rate(model="gemma4:e4b", input_per_mtok=0.02, output_per_mtok=0.10) if cx else None,
    # OpenRouter list price for openai/gpt-oss-20b
    cx.Rate(model="gpt-oss:20b", input_per_mtok=0.03, output_per_mtok=0.14) if cx else None,
    # Stand-in: same as OpenAI text-embedding-3-small (output_per_mtok must still be given)
    cx.Rate(model="nomic-embed-text", input_per_mtok=0.02, output_per_mtok=0.0) if cx else None,
]
DEMO_RATES = [r for r in DEMO_RATES if r is not None]


def backend() -> str:
    """The active telemetry backend: ``createx``, ``azure`` or ``none``."""
    wanted = (os.getenv("TELEMETRY_BACKEND") or "").strip().lower()
    if wanted in ("createx", "azure", "none"):
        if wanted == "createx" and cx is None:
            logger.warning("TELEMETRY_BACKEND=createx but createx-observe is not installed; telemetry is off")
            return "none"
        return wanted
    if cx is not None:
        return "createx"
    return "azure" if os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING") else "none"


def _app_version() -> str:
    try:
        return importlib.metadata.version("fastapi_app")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def setup_observability(exporter: Any = None) -> bool:
    """Call createx ``init`` once, before the FastAPI app (and anything that imports it) is created.

    Configuration comes from the library's own ``CREATEX_OBSERVE_*`` variables (service name, environment,
    capture, endpoint, ...); the defaults here are ``demo`` and ``redacted``. ``exporter`` replaces the OTLP
    exporter: ``scripts/conformance_check.py`` passes the library's in-memory capture.
    """
    if backend() != "createx":
        return False
    assert cx is not None
    if cx.is_initialized():  # the caller (conformance script, tests) already did it
        return True
    return cx.init(
        service_name=os.getenv("CREATEX_OBSERVE_SERVICE_NAME") or SERVICE_NAME,
        environment=os.getenv("CREATEX_OBSERVE_ENVIRONMENT") or DEFAULT_ENVIRONMENT,
        version=os.getenv("CREATEX_OBSERVE_VERSION") or _app_version(),
        capture=os.getenv("CREATEX_OBSERVE_CAPTURE") or DEFAULT_CAPTURE,
        instrument=INSTRUMENT,
        exporter=exporter,
        rates=DEMO_RATES,
    )


def instrument_app(app: Any) -> bool:
    """Attach the HTTP server span to ``app`` (the library's FastAPI helper; idempotent)."""
    if backend() != "createx":
        return False
    from createx_observe.integrations.fastapi import instrument

    return instrument(app)


def add_header_context(app: Any) -> None:
    """Read ``X-Run-Id`` / ``X-Session-Id`` / ``X-Scenario-Id`` into the context (the library's middleware).

    Without it a request that fails body validation (HTTP 422, the handler never runs) has no session, scenario
    or run on its root span. Call after ``instrument_app``.
    """
    if backend() == "createx":
        from createx_observe.integrations.fastapi import add_header_context as _add

        _add(app)


def instrument_engine(engine: Any) -> None:
    """Add one span per SQL statement (child of the retrieval step) to the SQLAlchemy engine."""
    if backend() != "createx":
        return
    from createx_observe.integrations.sqlalchemy import instrument_engine as _instrument

    _instrument(engine)


def shutdown_observability() -> None:
    if cx is not None and backend() == "createx":
        cx.shutdown()  # also undoes the SQLAlchemy instrumentor


# --- request context ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RequestContext:
    """Session, scenario and run of one chat request (all strings, never empty).

    The client passes ``session_id`` and ``scenario_id`` in the request body (``context.session_id``,
    ``context.scenario_id``). Without a session id every request is its own session; without a scenario id
    the scenario is ``adhoc``. ``run_id`` is generated per request and shared by the handler and the
    response stream, so both belong to one run.
    """

    session_id: str
    scenario_id: str
    run_id: str
    workflow_name: str
    feature: str

    def apply(self):
        """Context manager that sets the library context (no-op without the library)."""
        if backend() != "createx":
            return nullcontext()
        return cx.context(  # type: ignore[union-attr]
            session_id=self.session_id,
            scenario_id=self.scenario_id,
            run_id=self.run_id,
            workflow_name=self.workflow_name,
            feature=self.feature,
        )


def request_context(
    session_id: Optional[str], scenario_id: Optional[str], *, use_advanced_flow: bool, feature: str
) -> RequestContext:
    # The header middleware (add_header_context) has put X-Session-Id / X-Scenario-Id / run id in the library context.
    # Precedence: body value, then header value, then generated. The run id is shared with the middleware's context.
    header = cx.current_context() if backend() == "createx" else {}
    return RequestContext(
        session_id=(session_id or "").strip() or header.get("session.id") or f"session-{uuid.uuid4()}",
        scenario_id=(scenario_id or "").strip() or header.get("createx.scenario.id") or DEFAULT_SCENARIO_ID,
        run_id=header.get("createx.run.id") or str(uuid.uuid4()),
        workflow_name="rag_advanced" if use_advanced_flow else "rag_simple",
        feature=feature,
    )


# --- steps ---------------------------------------------------------------------------------------


class _NoopStep:
    """Stands in for ``cx.step(...)`` (and its handle) when the library is not active."""

    def __enter__(self) -> _NoopStep:
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False

    async def __aenter__(self) -> _NoopStep:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    def __call__(self, fn):
        return fn

    def __getattr__(self, name: str):
        return lambda *args, **kwargs: None


def step(kind: str, name: Optional[str] = None, **kwargs: Any):
    """``cx.step`` when createx is the active backend, else a no-op with the same shape."""
    if backend() != "createx":
        return _NoopStep()
    return cx.step(kind, name, **kwargs)  # type: ignore[union-attr]


def current_step():
    handle = cx.current_step() if cx is not None and backend() == "createx" else None
    return handle or _NoopStep()


def record_empty_retrieval(data_source: str) -> None:
    if backend() == "createx":
        cx.record_empty_retrieval(data_source)  # type: ignore[union-attr]


def record_fallback(from_: str, to: str, reason: str) -> None:
    """A handled deviation (the span stays OK): recorded as the library's ``createx.fallback`` event."""
    if backend() == "createx":
        cx.record_fallback(from_, to, reason)  # type: ignore[union-attr]


def set_root_io(input_value: Any = None, output_value: Any = None) -> None:
    """Put the user question / final answer on the current span (the HTTP server span in a handler).

    These are content attributes (``input.value`` / ``output.value``), so the capture mode decides whether
    and how they are exported. They make the trace list readable in viewers that show the root span's I/O.
    """
    if backend() != "createx":
        return
    from opentelemetry import trace

    span = trace.get_current_span()
    if input_value is not None:
        span.set_attribute("input.value", str(input_value))
    if output_value is not None:
        span.set_attribute("output.value", str(output_value))


def error_category(error: BaseException) -> str:
    """Map an exception that the chat handlers swallow to a contract error category."""
    if isinstance(error, APIError) and error.code == "content_filter":
        return "policy_block"
    if isinstance(error, RateLimitError):
        return "rate_limited"
    if isinstance(error, APITimeoutError):
        return "timeout"
    if isinstance(error, (APIError, APIConnectionError)):
        return "provider_error"
    return "unknown"


def record_request_error(error: BaseException) -> None:
    """Fail the current span (the HTTP server span in a handler).

    The chat handlers catch every exception and answer HTTP 200 with ``{"error": ...}``, so without this the
    server span would stay OK. The step span that failed already carries the error; this marks the request.
    """
    if backend() == "createx":
        cx.record_error(error_category(error), error)  # type: ignore[union-attr]
