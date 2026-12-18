"""Tests for the reference migration utility's safeguard and export handoff."""

import json
from collections.abc import Callable
from uuid import UUID, uuid7

import pytest
from destiny_sdk.references import ExportStatus
from pytest_httpx2 import HTTPXMock

from app.core.config import Environment
from cli.migrate_references import argument_parser, migrate_references
from tests.cli.conftest import DEST_URL, local_client

SOURCE_URL = "https://source.example.com/v1"
RESULT_URL = "https://source.blob.core.windows.net/exports/abc.jsonl?sig=redacted"


def _mock_export(httpx2_mock: HTTPXMock) -> None:
    """Stub a source export that completes immediately."""
    httpx2_mock.add_response(
        method="POST",
        url=f"{SOURCE_URL}/references/exports/",
        json={
            "id": str(uuid7()),
            "status": ExportStatus.COMPLETED.value,
            "export_format": "jsonl",
            "result_url": RESULT_URL,
            "n_references": 2,
            "error": None,
        },
    )


def test_production_destination_is_not_a_valid_choice(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The one safeguard: argparse won't accept production as a destination."""
    with pytest.raises(SystemExit):
        argument_parser().parse_args(
            ["--reference-id-file", "ids.txt", "--dest-env", "production"]
        )

    assert "invalid choice: 'production'" in capsys.readouterr().err


def test_signed_export_url_is_handed_over_unmodified(
    httpx2_mock: HTTPXMock,
    mock_import: Callable[[UUID, list[UUID], str], None],
) -> None:
    """The destination imports the source's file by URL; nothing is rewritten."""
    record_id, batch_id = uuid7(), uuid7()
    _mock_export(httpx2_mock)
    mock_import(record_id, [batch_id], RESULT_URL)

    with (
        local_client(SOURCE_URL) as source_client,
        local_client(DEST_URL) as dest_client,
    ):
        migrate_references(
            source_client=source_client,
            dest_client=dest_client,
            source_env=Environment.PRODUCTION,
            reference_ids=[str(uuid7()), str(uuid7())],
            notes="test",
            poll_interval=0,
        )

    batch_request = next(
        request
        for request in httpx2_mock.get_requests()
        if request.method == "POST" and request.url.path.endswith("/batches/")
    )
    assert json.loads(batch_request.content)["storage_url"] == RESULT_URL


def test_ids_beyond_the_chunk_size_become_separate_batches(
    httpx2_mock: HTTPXMock,
    mock_import: Callable[[UUID, list[UUID], str], None],
) -> None:
    """Chunking splits one import record into a batch per export."""
    record_id = uuid7()
    batch_ids = [uuid7(), uuid7()]
    for _ in batch_ids:
        _mock_export(httpx2_mock)
    mock_import(record_id, batch_ids, RESULT_URL)

    with (
        local_client(SOURCE_URL) as source_client,
        local_client(DEST_URL) as dest_client,
    ):
        migrate_references(
            source_client=source_client,
            dest_client=dest_client,
            source_env=Environment.PRODUCTION,
            reference_ids=[str(uuid7()) for _ in range(3)],
            notes="test",
            export_chunk_size=2,
            poll_interval=0,
        )

    export_sizes = [
        len(json.loads(request.content))
        for request in httpx2_mock.get_requests()
        if request.method == "POST"
        and request.url.path.endswith("/references/exports/")
    ]
    assert export_sizes == [2, 1]
