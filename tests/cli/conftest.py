"""Shared stubs for CLI tests that drive the imports API."""

from collections.abc import Callable
from uuid import UUID

import httpx2
import pytest
from destiny_sdk.imports import ImportBatchStatus
from pytest_httpx2 import HTTPXMock

from app.core.config import Environment
from cli.client import get_client

DEST_URL = "https://dest.example.com/v1"


def local_client(url: str) -> httpx2.Client:
    """
    Build a client for an arbitrary base URL with no authentication.

    Must stay on a local environment. A real one attaches the SDK's OAuth
    middleware, which acquires a token on every request over its own connection
    — outside the transport ``pytest_httpx2`` patches — so these tests would
    prompt an interactive login.
    """
    return get_client(Environment.LOCAL, url)


@pytest.fixture
def mock_registration(
    httpx2_mock: HTTPXMock,
) -> Callable[[UUID, list[UUID], str], None]:
    """Stub the destination's record, batch and finalise endpoints."""

    def _mock(record_id: UUID, batch_ids: list[UUID], storage_url: str) -> None:
        httpx2_mock.add_response(
            method="POST",
            url=f"{DEST_URL}/imports/records/",
            json={
                "id": str(record_id),
                "searched_at": "2026-08-06T00:00:00Z",
                "processor_name": "cli.test",
                "processor_version": "1.0.0",
                "expected_reference_count": 2,
                "source_name": "test",
                "status": "created",
            },
        )
        for batch_id in batch_ids:
            httpx2_mock.add_response(
                method="POST",
                url=f"{DEST_URL}/imports/records/{record_id}/batches/",
                json={
                    "id": str(batch_id),
                    "storage_url": storage_url,
                    "import_record_id": str(record_id),
                    "status": ImportBatchStatus.CREATED.value,
                },
            )
        httpx2_mock.add_response(
            method="PATCH",
            url=f"{DEST_URL}/imports/records/{record_id}/finalise/",
            json={},
        )

    return _mock


@pytest.fixture
def mock_import(
    httpx2_mock: HTTPXMock,
    mock_registration: Callable[[UUID, list[UUID], str], None],
) -> Callable[[UUID, list[UUID], str], None]:
    """Stub registration, then each batch's status and summary reads."""

    def _mock(record_id: UUID, batch_ids: list[UUID], storage_url: str) -> None:
        mock_registration(record_id, batch_ids, storage_url)
        for batch_id in batch_ids:
            batch = {
                "id": str(batch_id),
                "storage_url": storage_url,
                "import_record_id": str(record_id),
            }
            httpx2_mock.add_response(
                method="GET",
                url=f"{DEST_URL}/imports/records/{record_id}/batches/{batch_id}/",
                json=batch | {"status": ImportBatchStatus.COMPLETED.value},
            )
            httpx2_mock.add_response(
                method="GET",
                url=(
                    f"{DEST_URL}/imports/records/{record_id}"
                    f"/batches/{batch_id}/summary/"
                ),
                json=batch
                | {
                    "import_batch_id": str(batch_id),
                    "import_batch_status": ImportBatchStatus.COMPLETED.value,
                    "results": {"completed": 2},
                    "failure_details": None,
                },
            )

    return _mock
