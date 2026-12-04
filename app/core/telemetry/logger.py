"""Functionality for logging with structured attributes."""

import logging
import random
import sys
from typing import TYPE_CHECKING, cast

import structlog
from opentelemetry import trace
from opentelemetry.sdk._logs import LoggingHandler
from opentelemetry.trace import SpanContext
from opentelemetry.util.types import AnyValue

if TYPE_CHECKING:
    from app.core.config import LogLevel, LogSamplingConfig


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    """Get a structured logger with the given name."""
    return structlog.get_logger(name)


# https://github.com/open-telemetry/opentelemetry-python/issues/3649#issuecomment-2295549483
class AttrFilteredLoggingHandler(LoggingHandler):
    """Logging handler that filters out specific attributes from log records."""

    _drop_attributes = ("_logger", "websocket")

    @staticmethod
    def _get_attributes(record: logging.LogRecord) -> dict[str, AnyValue]:
        """Get attributes from the log record, filtering out specific ones."""
        attributes = dict(LoggingHandler._get_attributes(record))  # noqa: SLF001
        for attr in AttrFilteredLoggingHandler._drop_attributes:
            if attr in attributes:
                del attributes[attr]
        return attributes


def format_span_context(span_context: SpanContext) -> dict[str, str]:
    """Render trace and span ids as the hex strings OpenTelemetry uses on the wire."""
    return {
        "trace_id": format(span_context.trace_id, "032x"),
        "span_id": format(span_context.span_id, "016x"),
    }


def add_trace_context(
    _logger: object, _method_name: str, event_dict: structlog.typing.EventDict
) -> structlog.typing.EventDict:
    """Add the active trace and span ids so a console line can be correlated."""
    span_context = trace.get_current_span().get_span_context()
    if span_context.is_valid:
        event_dict.update(format_span_context(span_context))
    return event_dict


def filter_otel_attributes(
    _logger: object, _method_name: str, event_dict: structlog.typing.EventDict
) -> structlog.typing.EventDict:
    """Filter out attributes that are unnecessary for OpenTelemetry."""
    # Remove timestamp from the event so we can aggregate event bodies
    # otel will add its own timestamp to the event
    event_dict.pop("timestamp", None)
    # OTLP carries trace context on the record, so the body would only repeat it.
    event_dict.pop("trace_id", None)
    event_dict.pop("span_id", None)
    return event_dict


class ElasticTransportFilter(logging.Filter):
    """Filter out logs from the elastic_transport.transport logger."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Return True if the log should pass through, False to drop it."""
        return record.name != "elastic_transport.transport"


class UvicornAccessFilter(logging.Filter):
    """Filter out uvicorn's access log, which duplicates LoggerMiddleware."""

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: ARG002
        """Return False to drop every uvicorn access record."""
        return False


class OrphanLogLevelSamplingFilter(logging.Filter):
    """
    Logging filter that samples orphan logs based on their level.

    Orphan logs are those not associated with any trace/span. These are hence not
    sampled by Refinery, so we apply our own head sampling here.

    This filter randomly drops logs based on configured sampling rates per level.
    A rate of 1.0 means all logs pass through, 0.0 means all logs are dropped.

    The global log level threshold takes precedence; this filter only further reduces
    the number of logs sent to OpenTelemetry.
    """

    def __init__(self, sampling_config: "LogSamplingConfig") -> None:
        """
        Initialize the filter with per-level sampling rates.

        :param sampling_config: Configuration for log sampling rates.
        :type sampling_config: LogSamplingConfig
        """
        super().__init__()
        self._sampling_config = sampling_config

    def filter(self, record: logging.LogRecord) -> bool:
        """Return True if the log should pass through, False to drop it."""
        if trace.get_current_span().get_span_context().is_valid:
            return True

        rate = self._sampling_config.get_rate(record.levelname)

        if rate == 0.0:
            return False
        if rate == 1.0:
            return True
        return random.random() < rate  # noqa: S311


class LoggerConfigurer:
    """Class to configure application logging."""

    def __init__(self) -> None:
        """Initialize the logger configurer."""
        self._root_logger = logging.root
        self._root_logger.handlers.clear()

        logging.getLogger("uvicorn.access").disabled = True
        # uvicorn's dictConfig runs after this import and resets `disabled`,
        # but leaves filters alone, so the filter is what actually holds.
        logging.getLogger("uvicorn.access").addFilter(UvicornAccessFilter())
        # pyld emits verbose INFO logs during JSON-LD expansion
        logging.getLogger("pyld").setLevel(logging.WARNING)

        self._hydrating_processors = cast(
            list[structlog.types.Processor],
            [
                structlog.contextvars.merge_contextvars,
                structlog.processors.TimeStamper(fmt="iso", utc=True),
                structlog.processors.add_log_level,
                structlog.stdlib.add_logger_name,
                add_trace_context,
            ],
        )

    def configure_console_logger(
        self, log_level: "LogLevel", *, rich_rendering: bool
    ) -> None:
        """
        Configure the logging for the application.

        This function disables the default logging for uvicorn and sets up
        structlog with a specific configuration. The configuration includes
        merging context variables, adding log levels, rendering stack info,
        setting exception info, timestamping logs in ISO format with UTC,
        and rendering logs to the console.
        """
        if structlog.is_configured():
            return

        console_render_processors = [
            structlog.processors.StackInfoRenderer(),
            structlog.dev.set_exc_info
            if rich_rendering
            else structlog.processors.ExceptionRenderer(),
            structlog.dev.ConsoleRenderer(
                exception_formatter=structlog.dev.RichTracebackFormatter(
                    show_locals=False
                )
            )
            if rich_rendering
            else structlog.processors.LogfmtRenderer(),
        ]

        # Configure structlog
        # This applies to application logging (use structlog.get_logger()!)
        structlog.configure(
            wrapper_class=structlog.make_filtering_bound_logger(log_level),
            logger_factory=structlog.stdlib.LoggerFactory(),
            processors=[
                *self._hydrating_processors,
                structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
            ],
            cache_logger_on_first_use=True,
        )

        # Override root python logging
        # This primarily applies to third-party libraries
        handler = logging.StreamHandler(sys.stdout)
        # On the handler rather than the logger's level, so OTEL output is unaffected.
        handler.addFilter(ElasticTransportFilter())
        handler.setFormatter(
            structlog.stdlib.ProcessorFormatter(
                processors=[
                    structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                    *console_render_processors,
                ],
                foreign_pre_chain=self._hydrating_processors,
            )
        )
        self._root_logger.addHandler(handler)
        self._root_logger.setLevel(getattr(logging, log_level.upper()))

    def route_uvicorn_logs_to_root(self) -> None:
        """
        Send uvicorn's own logs through our handlers only.

        Call after uvicorn has configured logging: its dictConfig adds a plain
        stderr handler, so until then every record is rendered twice.
        """
        uvicorn_logger = logging.getLogger("uvicorn")
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True

    def configure_otel_logger(
        self, handler: LoggingHandler, orphan_log_sampling_config: "LogSamplingConfig"
    ) -> None:
        """Configure the OpenTelemetry logger."""
        otel_render_processors = cast(
            list[structlog.types.Processor],
            [
                filter_otel_attributes,
                structlog.processors.ExceptionRenderer(
                    exception_formatter=structlog.tracebacks.ExceptionDictTransformer(
                        show_locals=False
                    )
                ),
                structlog.processors.JSONRenderer(
                    sort_keys=True,
                    ensure_ascii=False,
                    indent=None,
                    separators=(",", ":"),
                ),
            ],
        )

        handler.addFilter(OrphanLogLevelSamplingFilter(orphan_log_sampling_config))
        handler.setFormatter(
            structlog.stdlib.ProcessorFormatter(
                processors=[
                    structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                    *otel_render_processors,
                ],
                foreign_pre_chain=self._hydrating_processors,
            )
        )
        self._root_logger.addHandler(handler)


logger_configurer = LoggerConfigurer()
