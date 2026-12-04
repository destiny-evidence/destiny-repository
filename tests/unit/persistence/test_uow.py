"""Tests for the unit of work's rollback logging."""

import logging

import pytest

from app.core.exceptions import SQLNotFoundError
from tests.uow_utils import FakeUnitOfWork

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    "exception",
    [SQLNotFoundError("missing", "Reference", "id", "x"), RuntimeError("boom")],
    ids=lambda exception: type(exception).__name__,
)
async def test_rollback_leaves_the_error_log_to_the_caller(
    caplog: pytest.LogCaptureFixture, exception: Exception
) -> None:
    """Expected or not, a rollback logs a warning and re-raises."""
    with caplog.at_level(logging.INFO), pytest.raises(type(exception)):
        async with FakeUnitOfWork():
            raise exception

    rollback_levels = [
        record.levelno
        for record in caplog.records
        if "Rolling back unit of work." in record.getMessage()
    ]
    assert rollback_levels == [logging.WARNING]
