"""Tests for the unit of work's rollback logging."""

import logging

import pytest

from app.core.exceptions import (
    DeduplicationNotFoundError,
    ESNotFoundError,
    ESQueryError,
    SQLIntegrityError,
    SQLNotFoundError,
)
from app.persistence.uow import AsyncUnitOfWorkBase

pytestmark = pytest.mark.anyio


class FakeUnitOfWork(AsyncUnitOfWorkBase):
    """A unit of work with nothing to roll back or commit."""

    async def rollback(self) -> None:
        pass

    async def commit(self) -> None:
        pass


def _rollback_levels(caplog: pytest.LogCaptureFixture) -> list[int]:
    return [
        record.levelno
        for record in caplog.records
        if "Rolling back unit of work." in record.getMessage()
    ]


@pytest.mark.parametrize(
    "exception",
    [
        SQLNotFoundError("missing", "Reference", "id", "x"),
        ESNotFoundError("missing", "Reference", "id", "x"),
        DeduplicationNotFoundError("missing"),
        SQLIntegrityError("clash", "Reference", "id"),
        ESQueryError("bad query"),
    ],
    ids=lambda exception: type(exception).__name__,
)
async def test_expected_failures_roll_back_with_a_warning(
    caplog: pytest.LogCaptureFixture, exception: Exception
) -> None:
    """Not-found, integrity and rejected-query errors aren't alert-worthy."""
    with caplog.at_level(logging.INFO), pytest.raises(type(exception)):
        async with FakeUnitOfWork():
            raise exception

    assert _rollback_levels(caplog) == [logging.WARNING]


async def test_unexpected_failure_rolls_back_with_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Anything else is logged at error level."""
    with caplog.at_level(logging.INFO), pytest.raises(RuntimeError):
        async with FakeUnitOfWork():
            raise RuntimeError

    assert _rollback_levels(caplog) == [logging.ERROR]
