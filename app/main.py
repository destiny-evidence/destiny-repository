"""Main module for the DESTINY Climate and Health Repository API."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.root import register_api
from app.core.config import get_settings
from app.core.telemetry.logger import get_logger, logger_configurer
from app.core.telemetry.otel import configure_otel
from app.core.telemetry.sentry import configure_sentry
from app.persistence.blob.repository import close_blob_clients
from app.persistence.es.client import es_manager
from app.persistence.sql.session import db_manager
from app.tasks import broker

logger = get_logger(__name__)
settings = get_settings()
logger_configurer.configure_console_logger(
    log_level=settings.log_level, rich_rendering=settings.running_locally
)

if settings.otel_config and settings.otel_enabled:
    configure_otel(
        settings.otel_config,
        settings.app_name,
        settings.toml.app_version,
        settings.env,
        settings.trace_repr,
    )

configure_sentry(
    settings.sentry_dsn, settings.env, settings.app_name, settings.toml.app_version
)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Lifespan hook for FastAPI."""
    logger_configurer.route_uvicorn_logs_to_root()
    db_manager.init(settings.db_config, settings.app_name)
    await es_manager.init(settings.es_config)
    await broker.startup()

    yield

    await broker.shutdown()
    await db_manager.close()
    await es_manager.close()
    await close_blob_clients()


app = register_api(
    lifespan, settings.cors_allow_origins, otel_enabled=settings.otel_enabled
)
