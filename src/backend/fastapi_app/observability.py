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

import contextvars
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

# Instrumentors enabled in init(). The library's "auto" would also turn on httpx, whose client spans
# duplicate the LLM and embedding spans (same call, no content, plus a URL). See INTEGRATION_NOTES.md.
INSTRUMENT = ["openai", "fastapi"]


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
    # The ASGI middleware makes one span per "http.response.body" message: ~150 empty spans for one streamed
    # answer, and an "http receive" span that lasts as long as the stream. Neither says anything useful.
    os.environ.setdefault("OTEL_PYTHON_ASGI_EXCLUDE_SPANS", "send,receive")
    return cx.init(
        service_name=os.getenv("CREATEX_OBSERVE_SERVICE_NAME") or SERVICE_NAME,
        environment=os.getenv("CREATEX_OBSERVE_ENVIRONMENT") or DEFAULT_ENVIRONMENT,
        version=os.getenv("CREATEX_OBSERVE_VERSION") or _app_version(),
        capture=os.getenv("CREATEX_OBSERVE_CAPTURE") or DEFAULT_CAPTURE,
        instrument=INSTRUMENT,
        exporter=exporter,
    )


def instrument_app(app: Any) -> bool:
    """Attach the HTTP server span to ``app`` (the library's FastAPI helper; idempotent)."""
    if backend() != "createx":
        return False
    from createx_observe.integrations.fastapi import instrument

    return instrument(app)


def add_header_context(app: Any) -> None:
    """Add ``HeaderContextMiddleware`` (call after ``instrument_app``)."""
    if backend() == "createx":
        app.add_middleware(HeaderContextMiddleware)


def instrument_engine(engine: Any) -> None:
    """Add one span per SQL statement (child of the retrieval step) to the SQLAlchemy engine."""
    if backend() != "createx":
        return
    from opentelemetry import trace
    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

    SQLAlchemyInstrumentor().instrument(engine=engine, tracer_provider=trace.get_tracer_provider())


def shutdown_observability() -> None:
    if cx is not None and backend() == "createx":
        from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

        # SQLAlchemyInstrumentor is a process-wide singleton that ignores a second instrument() call; without
        # this a second app in the same process (tests, scripts/conformance_check.py) would get no SQL spans.
        SQLAlchemyInstrumentor().uninstrument()
        cx.shutdown()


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


# Values from the optional X-Session-Id / X-Scenario-Id headers (see HeaderContextMiddleware). They exist so
# that a request which fails body validation (HTTP 422, the handler never runs) still has a session and scenario.
_header_ids: contextvars.ContextVar[dict[str, str]] = contextvars.ContextVar("header_ids", default={})


class HeaderContextMiddleware:
    """Pure ASGI middleware: read ``X-Session-Id`` / ``X-Scenario-Id`` and set the telemetry context.

    Runs inside the server span (the instrumentor's middleware is outermost), so the root span of a request that
    never reaches the handler (422) carries session, scenario and run id. Precedence for the chat handlers:
    ``context.session_id`` / ``context.scenario_id`` in the body win, then the headers, then a generated
    session (``session-<uuid>``) and the scenario ``adhoc``. The run id is generated here and reused by the handler.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or backend() != "createx":
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1").strip() for k, v in scope.get("headers", [])}
        ids = {"run_id": str(uuid.uuid4())}
        if headers.get("x-session-id"):
            ids["session_id"] = headers["x-session-id"]
        if headers.get("x-scenario-id"):
            ids["scenario_id"] = headers["x-scenario-id"]
        if len(ids) == 1:  # no header: nothing to add, the handler sets the context
            return await self.app(scope, receive, send)
        token = _header_ids.set(ids)
        try:
            with cx.context(  # type: ignore[union-attr]
                session_id=ids.get("session_id") or f"session-{uuid.uuid4()}",
                scenario_id=ids.get("scenario_id") or DEFAULT_SCENARIO_ID,
                run_id=ids["run_id"],
            ):
                await self.app(scope, receive, send)
        finally:
            _header_ids.reset(token)


def request_context(
    session_id: Optional[str], scenario_id: Optional[str], *, use_advanced_flow: bool, feature: str
) -> RequestContext:
    header = _header_ids.get()
    return RequestContext(
        session_id=(session_id or "").strip() or header.get("session_id") or f"session-{uuid.uuid4()}",
        scenario_id=(scenario_id or "").strip() or header.get("scenario_id") or DEFAULT_SCENARIO_ID,
        run_id=header.get("run_id") or str(uuid.uuid4()),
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
