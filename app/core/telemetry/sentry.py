"""Report error logs to Sentry, linked to their OpenTelemetry trace."""

from __future__ import annotations

import logging
import sys
import threading
import time
from typing import TYPE_CHECKING, Any

import sentry_sdk
from sentry_sdk.integrations.logging import EventHandler, LoggingIntegration
from sentry_sdk.integrations.otlp import OTLPIntegration

if TYPE_CHECKING:
    from collections.abc import MutableMapping
    from types import TracebackType

    from sentry_sdk.types import Event, Hint

    from app.core.config import Environment

    ExcInfo = tuple[type[BaseException], BaseException, TracebackType | None]

# Events allowed for the same error, per process, in each window.
MAX_REPEATS = 5
REPEAT_WINDOW_SECONDS = 3600

# Keys structlog adds for its own renderers, which Sentry already records.
_STRUCTLOG_RESERVED_KEYS = frozenset(
    ("event", "exc_info", "level", "logger", "timestamp")
)


def _resolve_exc_info(value: object) -> ExcInfo | tuple[None, None, None] | None:
    """Turn a structlog ``exc_info`` value into the tuple stdlib logging uses."""
    if value is True:
        return sys.exc_info()
    if isinstance(value, BaseException):
        return (type(value), value, value.__traceback__)
    if isinstance(value, tuple):
        return value  # type: ignore[return-value]
    return None


class StructlogEventHandler(EventHandler):
    """
    Sentry's logging event handler, taught to read structlog records.

    Our structlog setup hands stdlib logging the event dict as the record's
    message, with any exception inside it rather than on ``record.exc_info``.
    Sentry's own handler would report the dict as text and lose the stack trace,
    so each structlog record is rebuilt as a plain one before it's reported.
    """

    def emit(self, record: logging.LogRecord) -> None:
        """Report the record, rebuilding it first if structlog created it."""
        if isinstance(record.msg, dict):
            record = self._from_structlog(record, record.msg)
        super().emit(record)

    @staticmethod
    def _from_structlog(
        record: logging.LogRecord, fields: dict[str, Any]
    ) -> logging.LogRecord:
        plain = logging.makeLogRecord(vars(record))
        plain.msg = str(fields.get("event", ""))
        plain.args = ()
        plain.exc_info = _resolve_exc_info(fields.get("exc_info"))  # type: ignore[assignment]
        plain.exc_text = None
        plain._structlog_fields = {  # noqa: SLF001
            key: value
            for key, value in fields.items()
            if key not in _STRUCTLOG_RESERVED_KEYS
        }
        return plain

    def _extra_from_record(
        self, record: logging.LogRecord
    ) -> MutableMapping[str, object]:
        extra = super()._extra_from_record(record)
        extra.update(getattr(record, "_structlog_fields", {}))
        return extra


class RepeatedErrorThrottle:
    """
    Drop repeats of the same error above a fixed rate, per process.

    Errors count as the same when they share a logger, message, exception type
    and the place the exception was raised, so one burst can't use up the Sentry
    quota while a different error still gets through.
    """

    def __init__(self, max_events: int, window_seconds: float) -> None:
        """
        Initialise the throttle.

        :param max_events: Events allowed for each error within a window.
        :param window_seconds: Length of each window, in seconds.
        """
        self._max_events = max_events
        self._window_seconds = window_seconds
        # For each error: when its window started, and events sent in it.
        self._counts: dict[tuple[object, ...], tuple[float, int]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _key(event: Event) -> tuple[object, ...]:
        exceptions = event.get("exception", {}).get("values") or []
        exception = exceptions[-1] if exceptions else {}
        frames = (exception.get("stacktrace") or {}).get("frames") or []
        # The innermost frame of our own code, as Sentry picks an issue's
        # culprit. Some libraries log every failure with one message template,
        # and many errors are raised inside library code, so neither the
        # message nor the innermost frame alone tells failures apart.
        culprit = next(
            (frame for frame in reversed(frames) if frame.get("in_app")),
            frames[-1] if frames else {},
        )
        return (
            event.get("logger"),
            (event.get("logentry") or {}).get("message"),
            exception.get("type"),
            culprit.get("module"),
            culprit.get("function"),
            culprit.get("lineno"),
        )

    def __call__(self, event: Event, _hint: Hint) -> Event | None:
        """Return the event, or None to drop it. Used as Sentry's ``before_send``."""
        key = self._key(event)
        now = time.monotonic()
        with self._lock:
            self._counts = {
                k: (started, count)
                for k, (started, count) in self._counts.items()
                if now - started < self._window_seconds
            }
            started, count = self._counts.get(key, (now, 0))
            if count >= self._max_events:
                return None
            self._counts[key] = (started, count + 1)
        return event


def configure_sentry(
    dsn: str | None,
    env: Environment,
    service_name: str,
    release: str,
    **init_options: Any,  # noqa: ANN401
) -> None:
    """
    Send everything logged at error level to Sentry, when a DSN is configured.

    Events carry the trace id of the OpenTelemetry span they were logged in, so
    they can be found in Honeycomb. Sentry's own tracing, trace propagator and
    framework integrations are left off, so traces and logs sent to Honeycomb are
    unchanged.

    :param dsn: The Sentry DSN. Nothing is set up without one.
    :param env: Sent as the event's environment, which alert rules filter on.
    :param service_name: Tags events with the process that sent them.
    :param release: The deployed version, so Sentry shows which deploy an error
        first appeared or regressed in.
    :param init_options: Extra options for ``sentry_sdk.init``. Only tests pass
        these, e.g. to swap in an in-memory transport.
    """
    if not dsn or sentry_sdk.get_client().is_active():
        return

    sentry_sdk.init(
        dsn=dsn,
        environment=env.value,
        release=release,
        integrations=[
            # Events come from StructlogEventHandler instead. Logs and their
            # context already go to Honeycomb, so none are sent as Sentry logs
            # or breadcrumbs.
            LoggingIntegration(level=None, event_level=None, breadcrumb_level=None),
            OTLPIntegration(
                setup_otlp_traces_exporter=False,
                setup_propagator=False,
                # Our exceptions record themselves on the span when created,
                # including ones that are caught and handled.
                capture_exceptions=False,
            ),
        ],
        auto_enabling_integrations=False,
        # Frame locals can hold credentials, e.g. API keys and auth headers.
        data_collection={"stack_frame_variables": False},
        before_send=RepeatedErrorThrottle(MAX_REPEATS, REPEAT_WINDOW_SECONDS),
        **init_options,
    )
    sentry_sdk.get_global_scope().set_tag("service", service_name)
    logging.root.addHandler(StructlogEventHandler(level=logging.ERROR))
