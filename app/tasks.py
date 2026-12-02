"""Tasks module for the DESTINY Climate and Health Repository API."""

from taskiq import AsyncBroker, InMemoryBroker, TaskiqEvents, TaskiqState
from taskiq.schedule_sources import LabelScheduleSource
from taskiq_aio_pika import AioPikaBroker

from app.core.azure_service_bus_broker import AzureServiceBusBroker
from app.core.config import Environment, get_settings
from app.core.telemetry.logger import logger_configurer
from app.core.telemetry.otel import configure_otel
from app.core.telemetry.sentry import configure_sentry
from app.core.telemetry.taskiq import (
    DefaultTaskPriorityMiddleware,
    TaskiqTracingMiddleware,
)
from app.persistence.blob.repository import close_blob_clients
from app.persistence.es.client import es_manager
from app.persistence.sql.session import db_manager

settings = get_settings()

logger_configurer.configure_console_logger(
    log_level=settings.log_level, rich_rendering=settings.running_locally
)

broker: AsyncBroker = AzureServiceBusBroker(
    namespace=settings.message_broker_namespace,
    queue_name=settings.message_broker_queue_name,
    priority_queue_name=settings.message_broker_priority_queue_name,
    low_priority_queue_name=settings.message_broker_low_priority_queue_name,
    max_lock_renewal_duration=settings.message_lock_renewal_duration,
)

if settings.env == Environment.LOCAL or settings.tests_use_rabbitmq:
    from opentelemetry.instrumentation.aio_pika import AioPikaInstrumentor

    AioPikaInstrumentor().instrument()
    # Declares the queue with x-max-priority so RabbitMQ honours
    # the AMQP priority property set from the "priority" label.
    broker = AioPikaBroker(settings.message_broker_url, max_priority=10)

elif settings.env == "test":
    broker = InMemoryBroker()

if not isinstance(broker, InMemoryBroker):
    broker.add_middlewares(DefaultTaskPriorityMiddleware())


# Add OpenTelemetry middleware to all brokers
if settings.otel_config and settings.otel_enabled:
    configure_otel(
        settings.otel_config,
        settings.app_name,
        settings.toml.app_version,
        settings.env,
        settings.trace_repr,
    )
    broker.add_middlewares(TaskiqTracingMiddleware())

configure_sentry(
    settings.sentry_dsn, settings.env, settings.app_name, settings.toml.app_version
)


@broker.on_event(TaskiqEvents.WORKER_STARTUP)
async def startup(_state: TaskiqState) -> None:
    """Initialize the database when the worker is ready."""
    db_manager.init(settings.db_config, settings.app_name)
    await es_manager.init(settings.es_config)


@broker.on_event(TaskiqEvents.WORKER_SHUTDOWN)
async def shutdown(_state: TaskiqState) -> None:
    """Close DB connections when the worker is shutting down."""
    await db_manager.close()
    await es_manager.close()
    await close_blob_clients()


# Scheduler for development - only active in local environment
scheduler = None
if settings.env == Environment.LOCAL:
    from taskiq import TaskiqScheduler

    scheduler = TaskiqScheduler(broker=broker, sources=[LabelScheduleSource(broker)])
