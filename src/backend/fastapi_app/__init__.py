import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TypedDict

import fastapi
from dotenv import load_dotenv
from openai import AsyncOpenAI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from fastapi_app import observability
from fastapi_app.dependencies import (
    FastAPIAppContext,
    common_parameters,
    create_async_sessionmaker,
    get_azure_credential,
)
from fastapi_app.openai_clients import create_openai_chat_client, create_openai_embed_client
from fastapi_app.postgres_engine import create_postgres_engine_from_env

logger = logging.getLogger("ragapp")


class State(TypedDict):
    sessionmaker: async_sessionmaker[AsyncSession]
    context: FastAPIAppContext
    chat_client: AsyncOpenAI
    embed_client: AsyncOpenAI


@asynccontextmanager
async def lifespan(app: fastapi.FastAPI) -> AsyncIterator[State]:
    context = await common_parameters()
    azure_credential = None
    if (
        os.getenv("OPENAI_CHAT_HOST") == "azure"
        or os.getenv("OPENAI_EMBED_HOST") == "azure"
        or os.getenv("POSTGRES_HOST", "").endswith(".database.azure.com")
    ):
        azure_credential = await get_azure_credential()
    engine = await create_postgres_engine_from_env(azure_credential)
    sessionmaker = await create_async_sessionmaker(engine)
    chat_client = await create_openai_chat_client(azure_credential)
    embed_client = await create_openai_embed_client(azure_credential)
    telemetry = observability.backend()
    if telemetry == "createx":
        observability.instrument_engine(engine.sync_engine)
    elif telemetry == "azure":
        from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

        SQLAlchemyInstrumentor().instrument(engine=engine.sync_engine)
    yield {"sessionmaker": sessionmaker, "context": context, "chat_client": chat_client, "embed_client": embed_client}
    await engine.dispose()
    observability.shutdown_observability()


def create_app(testing: bool = False):
    if os.getenv("RUNNING_IN_PRODUCTION"):
        # You may choose to reduce this to logging.WARNING for production
        logging.basicConfig(level=logging.INFO)
    else:
        if not testing:
            load_dotenv(override=True)
        logging.basicConfig(level=logging.INFO)

    # Turn off particularly noisy INFO level logs from Azure Core SDK:
    logging.getLogger("azure.core.pipeline.policies.http_logging_policy").setLevel(logging.WARNING)
    logging.getLogger("azure.identity").setLevel(logging.WARNING)

    # Telemetry must be set up before the FastAPI app object is created. Exactly one backend is active
    # (see fastapi_app/observability.py): createx-observe, the legacy Azure Monitor setup, or none.
    telemetry = observability.backend()
    if telemetry == "createx":
        observability.setup_observability()
    elif telemetry == "azure" and os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING"):
        from azure.monitor.opentelemetry import configure_azure_monitor
        from opentelemetry.instrumentation.openai import OpenAIInstrumentor

        logger.info("Configuring Azure Monitor")
        configure_azure_monitor(logger_name="ragapp")
        # OpenAI SDK requests use httpx, so are thus not auto-instrumented:
        OpenAIInstrumentor().instrument()

    app = fastapi.FastAPI(docs_url="/docs", lifespan=lifespan)
    observability.instrument_app(app)
    observability.add_header_context(app)

    from fastapi_app.routes import api_routes, frontend_routes

    app.include_router(api_routes.router)
    app.mount("/", frontend_routes.router)

    return app
