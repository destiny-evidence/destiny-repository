"""Fixtures for telemetry tests."""

import logging
from collections.abc import Generator

import pytest
import structlog


@pytest.fixture
def _restore_logging_config() -> Generator[None]:
    """Snapshot and restore root handlers and structlog config around a reconfigure."""
    saved_structlog = structlog.get_config()
    root_handlers, root_level = logging.root.handlers[:], logging.root.level
    yield
    logging.root.handlers[:] = root_handlers
    logging.root.setLevel(root_level)
    structlog.configure(**saved_structlog)
