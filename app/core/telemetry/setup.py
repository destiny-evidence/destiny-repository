"""Set up telemetry for a process."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.telemetry.otel import configure_otel
from app.core.telemetry.sentry import configure_sentry

if TYPE_CHECKING:
    from app.core.config import TelemetrySettings


def configure_telemetry(settings: TelemetrySettings, service_name: str) -> None:
    """
    Send telemetry to Honeycomb and error logs to Sentry, where configured.

    :param settings: The process's settings.
    :param service_name: Names the process in Honeycomb and Sentry.
    """
    if settings.otel_config and settings.otel_enabled:
        configure_otel(
            settings.otel_config,
            service_name,
            settings.toml.app_version,
            settings.env,
            settings.trace_repr,
        )
    configure_sentry(
        settings.sentry_dsn, settings.env, service_name, settings.toml.app_version
    )
