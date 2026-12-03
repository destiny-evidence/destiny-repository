"""Tests for reporting error logs to Sentry."""

import logging
import os
import subprocess
import sys
import uuid
from collections.abc import Callable, Generator
from typing import Any
from unittest.mock import patch

import pytest
import sentry_sdk
import structlog
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import SpanKind
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport
from sentry_sdk.types import Event

from app.api.middleware import LoggerMiddleware
from app.core.config import Environment, LogLevel
from app.core.telemetry.logger import LoggerConfigurer
from app.core.telemetry.sentry import (
    MAX_REPEATS,
    RepeatedErrorThrottle,
    StructlogEventHandler,
    configure_sentry,
)

DSN = "https://public@sentry.example.com/1"
logger = structlog.get_logger("app.test")


class CapturingTransport(Transport):
    """Keep events in memory instead of sending them."""

    def __init__(self) -> None:
        """Start with nothing sent."""
        super().__init__()
        self.events: list[Event] = []
        self.item_types: list[str | None] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        """Keep the envelope's event, and the type of every item in it."""
        self.item_types.extend(item.type for item in envelope.items)
        event = envelope.get_event()
        if event is not None:
            self.events.append(event)


class RecordingHandler(logging.Handler):
    """Keep the records other handlers, such as the OTel one, would receive."""

    def __init__(self) -> None:
        """Start with no records."""
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Keep the record."""
        self.records.append(record)


Configure = Callable[..., CapturingTransport]


@pytest.fixture
def configure(_restore_logging_config: None) -> Generator[Configure]:
    """Configure logging as the app does, then Sentry with an in-memory transport."""
    structlog.reset_defaults()
    LoggerConfigurer().configure_console_logger(
        log_level=LogLevel.INFO, rich_rendering=False
    )

    def _configure(**kwargs: Any) -> CapturingTransport:  # noqa: ANN401
        transport = CapturingTransport()
        configure_sentry(
            DSN,
            Environment.STAGING,
            "test-service",
            "abc1234",
            transport=transport,
            **kwargs,
        )
        return transport

    yield _configure

    sentry_sdk.get_client().close()
    sentry_sdk.get_global_scope().set_client(None)
    sentry_sdk.get_global_scope().remove_tag("service")


def _raise(exc: BaseException) -> None:
    raise exc


class TestErrorLogs:
    """Which logs become Sentry events, and what they carry."""

    def test_error_with_exception_carries_stack_trace_and_trace_id(
        self, configure: Configure
    ):
        """The exception rides inside structlog's event dict, not on the record."""
        transport = configure()
        tracer = TracerProvider().get_tracer(__name__)

        with tracer.start_as_current_span("request") as span:
            try:
                _raise(ValueError("boom"))
            except ValueError:
                logger.exception("Failed to do the thing", reference_id="abc")
            trace_id = format(span.get_span_context().trace_id, "032x")

        (event,) = transport.events
        (exception,) = event["exception"]["values"]
        assert exception["type"] == "ValueError"
        assert exception["stacktrace"]["frames"]
        assert event["logentry"]["message"] == "Failed to do the thing"
        assert event["extra"]["reference_id"] == "abc"
        assert event["contexts"]["trace"]["trace_id"] == trace_id
        assert event["level"] == "error"
        assert event["environment"] == "staging"
        assert event["tags"]["service"] == "test-service"
        assert event["release"] == "abc1234"

    def test_exception_passed_as_exc_info(self, configure: Configure):
        """Code outside an except block can pass the exception itself."""
        transport = configure()

        logger.error("Lookup failed", exc_info=KeyError("missing"))

        (event,) = transport.events
        assert event["exception"]["values"][0]["type"] == "KeyError"

    def test_error_without_exception(self, configure: Configure):
        """An error log with no exception is still an event, with its fields."""
        transport = configure()

        logger.error("Export timed out", attempt=3)

        (event,) = transport.events
        assert "exception" not in event
        assert event["logentry"]["message"] == "Export timed out"
        assert event["extra"]["attempt"] == 3

    def test_stdlib_error_with_exception(self, configure: Configure):
        """Third-party libraries such as taskiq log through stdlib logging."""
        transport = configure()

        try:
            _raise(RuntimeError("task failed"))
        except RuntimeError:
            logging.getLogger("taskiq.receiver").exception("Exception found")

        (event,) = transport.events
        assert event["exception"]["values"][0]["type"] == "RuntimeError"
        assert event["logger"] == "taskiq.receiver"

    def test_warning_is_not_reported(self, configure: Configure):
        """Expected failures are logged as warnings and shouldn't alert."""
        transport = configure()

        logger.warning("Expected failure")

        assert transport.events == []

    def test_logs_are_not_sent_as_sentry_logs(self, configure: Configure):
        """Logs go to Honeycomb; Sentry logs would use a separate quota."""
        transport = configure()

        logger.info("Processing")
        logging.getLogger("taskiq.receiver").warning("Retrying")
        sentry_sdk.flush()

        assert "log" not in transport.item_types

    def test_events_carry_no_log_breadcrumbs(self, configure: Configure):
        """The Honeycomb trace already has the logs leading up to an error."""
        transport = configure()

        logger.info("Processing", reference_id="abc")
        logger.error("Failed")

        (event,) = transport.events
        assert event.get("breadcrumbs") in (None, {"values": []})

    def test_handled_exception_recorded_on_span_is_not_reported(
        self, configure: Configure
    ):
        """Our exceptions record themselves on the current span when created."""
        transport = configure()
        tracer = TracerProvider().get_tracer(__name__)

        with tracer.start_as_current_span("request") as span:
            try:
                _raise(ValueError("handled"))
            except ValueError as exc:
                span.record_exception(exc)

        assert transport.events == []

    def test_frame_locals_are_not_sent(self, configure: Configure):
        """Locals can hold credentials that Sentry's scrubbing doesn't recognise."""
        transport = configure()
        password = uuid.uuid4().hex

        def connect(url: str) -> None:
            msg = f"refused {len(url)}"
            raise ConnectionError(msg)

        try:
            connect(f"https://elastic:{password}@es.example.com")
        except ConnectionError:
            logger.exception("Failed to connect")

        (event,) = transport.events
        frames = event["exception"]["values"][0]["stacktrace"]["frames"]
        assert all("vars" not in frame for frame in frames)
        assert password not in str(event)

    def test_records_reaching_other_handlers_are_unchanged(self, configure: Configure):
        """The OTel handler must still get structlog's dict and its own exc_info."""
        recorder = RecordingHandler()
        logging.root.addHandler(recorder)
        configure()

        try:
            _raise(ValueError("boom"))
        except ValueError:
            logger.exception("Failed")

        (record,) = recorder.records
        assert isinstance(record.msg, dict)
        assert record.msg["exc_info"] is True
        assert record.exc_info is None


class TestConfiguration:
    """How configure_sentry sets up, or doesn't."""

    @pytest.mark.usefixtures("_restore_logging_config")
    def test_no_dsn_creates_no_client(self):
        """Sentry stays off unless a DSN is configured."""
        configure_sentry(None, Environment.STAGING, "test-service", "abc1234")

        assert not sentry_sdk.get_client().is_active()
        assert not any(
            isinstance(handler, StructlogEventHandler)
            for handler in logging.root.handlers
        )

    def test_otel_setup_is_left_alone(self):
        """
        Sentry mustn't replace our propagator or add an exporter to our provider.

        Sentry only does either the first time it's set up in a process, so this
        runs in a fresh one.
        """
        script = """
from opentelemetry import propagate, trace
from opentelemetry.sdk.trace import TracerProvider
from app.core.config import Environment
from app.core.telemetry.sentry import configure_sentry

trace.set_tracer_provider(TracerProvider())
processors = trace.get_tracer_provider()._active_span_processor._span_processors
textmap = propagate.get_global_textmap()
configure_sentry("https://public@sentry.example.com/1", Environment.STAGING, "t", "v")
assert propagate.get_global_textmap() is textmap, "propagator replaced"
assert (
    trace.get_tracer_provider()._active_span_processor._span_processors
    == processors
), "span processor added"
"""
        result = subprocess.run(  # noqa: S603
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "SENTRY_DSN": ""},
        )

        assert result.returncode == 0, result.stderr

    def test_framework_integrations_are_not_enabled(self, configure: Configure):
        """They would patch the libraries our OTel instrumentation already wraps."""
        configure()

        enabled = set(sentry_sdk.get_client().integrations)

        assert not enabled & {"fastapi", "starlette", "httpx2", "sqlalchemy"}


class TestThrottle:
    """Repeats of one error are capped, per process."""

    @staticmethod
    def _event(message: str, exc_type: str = "ValueError") -> Event:
        return {
            "logger": "app.test",
            "logentry": {"message": message},
            "exception": {"values": [{"type": exc_type}]},
        }

    def test_repeats_above_the_limit_are_dropped(self):
        """Only the first events in a window get through."""
        throttle = RepeatedErrorThrottle(max_events=2, window_seconds=60)

        with patch("app.core.telemetry.sentry.time.monotonic", return_value=0):
            results = [throttle(self._event("Failed"), {}) for _ in range(3)]

        assert [result is not None for result in results] == [True, True, False]

    def test_a_different_error_still_gets_through(self):
        """A new message or exception type is counted separately."""
        throttle = RepeatedErrorThrottle(max_events=1, window_seconds=60)

        with patch("app.core.telemetry.sentry.time.monotonic", return_value=0):
            throttle(self._event("Failed"), {})
            assert throttle(self._event("Failed"), {}) is None
            assert throttle(self._event("Failed", "KeyError"), {}) is not None
            assert throttle(self._event("Other failure"), {}) is not None

    def test_errors_raised_in_library_code_are_told_apart_by_our_code(self):
        """Two callers hitting the same library error get separate budgets."""
        throttle = RepeatedErrorThrottle(max_events=1, window_seconds=60)

        def raised_via(caller: str) -> Event:
            event = self._event("Exception found: %s")
            event["exception"]["values"][0]["stacktrace"] = {
                "frames": [
                    {"module": "app.tasks", "function": caller, "in_app": True},
                    {"module": "elastic_transport", "function": "perform_request"},
                ]
            }
            return event

        with patch("app.core.telemetry.sentry.time.monotonic", return_value=0):
            throttle(raised_via("import_references"), {})
            assert throttle(raised_via("import_references"), {}) is None
            assert throttle(raised_via("export_references"), {}) is not None

    def test_errors_raised_on_different_lines_are_counted_separately(self):
        """Sentry groups failures from two lines of one function as two issues."""
        throttle = RepeatedErrorThrottle(max_events=1, window_seconds=60)

        def raised_at(lineno: int) -> Event:
            event = self._event("Exception found: %s")
            event["exception"]["values"][0]["stacktrace"] = {
                "frames": [
                    {
                        "module": "app.tasks",
                        "function": "import_references",
                        "lineno": lineno,
                        "in_app": True,
                    },
                ]
            }
            return event

        with patch("app.core.telemetry.sentry.time.monotonic", return_value=0):
            throttle(raised_at(10), {})
            assert throttle(raised_at(10), {}) is None
            assert throttle(raised_at(20), {}) is not None

    def test_limit_resets_after_the_window(self):
        """An error that keeps happening is reported again in the next window."""
        throttle = RepeatedErrorThrottle(max_events=1, window_seconds=60)

        with patch("app.core.telemetry.sentry.time.monotonic", return_value=0):
            throttle(self._event("Failed"), {})
        with patch("app.core.telemetry.sentry.time.monotonic", return_value=61):
            assert throttle(self._event("Failed"), {}) is not None

    def test_throttle_applies_to_reported_logs(self, configure: Configure):
        """The throttle is wired in as Sentry's before_send."""
        transport = configure()

        for _ in range(MAX_REPEATS + 1):
            logger.error("Index unavailable")
        logger.error("Something else broke")

        messages = [event["logentry"]["message"] for event in transport.events]
        assert messages == ["Index unavailable"] * MAX_REPEATS + [
            "Something else broke"
        ]

    def test_failures_logged_with_one_template_are_counted_by_where_they_raised(
        self, configure: Configure
    ):
        """Task failures share one message template, whichever task raised."""
        transport = configure()
        task_logger = logging.getLogger("taskiq.receiver")

        def bursting_task() -> None:
            msg = "index unavailable"
            raise ValueError(msg)

        def other_task() -> None:
            msg = "bad payload"
            raise ValueError(msg)

        for task in [bursting_task] * (MAX_REPEATS + 1) + [other_task]:
            try:
                task()
            except ValueError as exc:
                task_logger.exception("Exception found: %s", exc)  # noqa: TRY401

        assert len(transport.events) == MAX_REPEATS + 1
        assert "bad payload" in str(transport.events[-1]["exception"])


def test_uncaught_route_exception_is_one_event_with_request_trace_id(
    configure: Configure,
    _span_exporter: InMemorySpanExporter,  # noqa: PT019
):
    """The request middleware logs it inside the request's span."""
    transport = configure()
    app = FastAPI()
    app.add_middleware(LoggerMiddleware)  # type: ignore[arg-type]

    @app.get("/boom")
    async def boom() -> None:
        _raise(RuntimeError("route failed"))

    FastAPIInstrumentor().instrument_app(app)
    _span_exporter.clear()

    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/boom").status_code == 500

    (server_span,) = [
        span
        for span in _span_exporter.get_finished_spans()
        if span.kind == SpanKind.SERVER
    ]
    (event,) = transport.events
    assert event["exception"]["values"][0]["type"] == "RuntimeError"
    assert event["contexts"]["trace"]["trace_id"] == format(
        server_span.context.trace_id, "032x"
    )
