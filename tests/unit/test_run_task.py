"""Tests for the scheduled job runner's failure logging."""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opentelemetry import trace

import app.run_task as run_task_module
from app.core.telemetry.logger import format_span_context
from tests.uow_utils import FakeUnitOfWork


@pytest.mark.usefixtures("_span_exporter")
def test_failing_task_logs_an_error_in_the_tasks_trace(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failure in a unit of work logs one error, under the task's own trace."""
    task_trace_ids: list[str] = []
    exception = RuntimeError("job failed")

    async def failing_task() -> None:
        span_context = trace.get_current_span().get_span_context()
        task_trace_ids.append(format_span_context(span_context)["trace_id"])
        async with FakeUnitOfWork():
            raise exception

    fake_module = MagicMock()
    fake_module.failing_task = failing_task

    with (
        patch.object(
            run_task_module.importlib, "import_module", return_value=fake_module
        ),
        patch.object(run_task_module.db_manager, "init"),
        patch.object(run_task_module.db_manager, "close", new=AsyncMock()),
        patch.object(run_task_module.es_manager, "init", new=AsyncMock()),
        patch.object(run_task_module.es_manager, "close", new=AsyncMock()),
        patch.object(run_task_module, "close_blob_clients", new=AsyncMock()),
        caplog.at_level(logging.INFO),
    ):
        exit_code = run_task_module.main(["fake.module:failing_task"])

    assert exit_code == 1
    errors = [
        record.msg
        for record in caplog.records
        if record.levelno >= logging.ERROR and isinstance(record.msg, dict)
    ]
    assert len(errors) == 1
    assert errors[0]["exc_info"] is True
    assert task_trace_ids
    assert errors[0]["trace_id"] == task_trace_ids[0]


def test_task_that_fails_to_import_logs_one_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An import failure is logged once, not once per layer it passes through."""
    with (
        patch.object(
            run_task_module.importlib,
            "import_module",
            side_effect=ImportError("no such module"),
        ),
        caplog.at_level(logging.INFO),
    ):
        exit_code = run_task_module.main(["missing.module:task"])

    assert exit_code == 1
    assert [r.levelno for r in caplog.records if r.levelno >= logging.ERROR] == [
        logging.ERROR
    ]
