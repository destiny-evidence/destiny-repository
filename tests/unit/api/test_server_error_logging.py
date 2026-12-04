"""Tests for how API failures are logged."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

import app.api.root as root_module
from app.core.exceptions import ParseError, VocabularyFetchError
from tests.uow_utils import FakeUnitOfWork


class BrandNewError(Exception):
    """An exception with a handler the app doesn't ship with."""


async def brand_new_exception_handler(
    _request: Request, _exception: BrandNewError
) -> JSONResponse:
    return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content={})


@asynccontextmanager
async def _noop_lifespan(_app: FastAPI) -> AsyncIterator[None]:
    yield


def _client_raising(exception: Exception) -> TestClient:
    app = root_module.register_api(_noop_lifespan, [], otel_enabled=True)

    @app.get("/boom")
    async def boom() -> None:
        async with FakeUnitOfWork():
            raise exception

    return TestClient(app, raise_server_exceptions=False)


def _records(caplog: pytest.LogCaptureFixture, level: int) -> list[dict]:
    return [
        record.msg
        for record in caplog.records
        if record.levelno == level and isinstance(record.msg, dict)
    ]


@pytest.mark.usefixtures("_span_exporter")
def test_handled_server_error_logs_once_with_exception_and_trace(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A handled 5xx raised in a unit of work gives one error log, with a trace."""
    exception = VocabularyFetchError("https://vocab.example/x", "boom")
    client = _client_raising(exception)

    with caplog.at_level(logging.INFO):
        response = client.get("/boom")

    assert response.status_code == status.HTTP_502_BAD_GATEWAY
    errors = _records(caplog, logging.ERROR)
    assert len(errors) == 1
    assert errors[0]["exc_info"] is exception
    assert errors[0]["trace_id"]
    assert any(
        record["event"] == "Server error"
        for record in _records(caplog, logging.WARNING)
    )


@pytest.mark.usefixtures("_span_exporter")
def test_new_server_error_handler_is_logged_without_its_own_logging(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A handler added to the app's table gets the error log for free."""
    monkeypatch.setitem(
        root_module.EXCEPTION_HANDLERS, BrandNewError, brand_new_exception_handler
    )
    exception = BrandNewError()
    client = _client_raising(exception)

    with caplog.at_level(logging.INFO):
        response = client.get("/boom")

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    errors = _records(caplog, logging.ERROR)
    assert len(errors) == 1
    assert errors[0]["exc_info"] is exception


@pytest.mark.usefixtures("_span_exporter")
def test_handled_client_error_is_not_logged_as_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A handled 4xx stays below error level."""
    client = _client_raising(ParseError("bad input"))

    with caplog.at_level(logging.INFO):
        response = client.get("/boom")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert _records(caplog, logging.ERROR) == []
