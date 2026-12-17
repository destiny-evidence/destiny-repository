"""Tests for posting several files as one import."""

import csv
import json
from collections.abc import Callable
from pathlib import Path
from uuid import UUID, uuid7

import pytest
from pytest_httpx2 import HTTPXMock

from cli.post_import_files import post_import_files
from tests.cli.conftest import DEST_URL, local_client

FILE_URLS = [
    f"https://store.blob.core.windows.net/files/part_{n}.jsonl?sig=s{n}" for n in (1, 2)
]


@pytest.mark.httpx2_mock(assert_all_responses_were_requested=False)
def test_every_file_becomes_a_batch_of_one_finalised_record(
    httpx2_mock: HTTPXMock,
    mock_import: Callable[[UUID, list[UUID], str], None],
    tmp_path: Path,
) -> None:
    """A batch per file under one record, finalised once all are added and listed."""
    record_id, batch_ids = uuid7(), [uuid7(), uuid7()]
    mock_import(record_id, batch_ids, FILE_URLS[0])

    with local_client(DEST_URL) as client:
        batch_file = post_import_files(
            client=client,
            file_urls=FILE_URLS,
            batch_dir=tmp_path,
            expected_reference_count=-1,
            processor_name="test",
            processor_version="1.0.0",
            source_name="test",
        )

    requests = httpx2_mock.get_requests()
    calls = [(request.method, request.url.path) for request in requests]
    batch_urls = [
        json.loads(request.content)["storage_url"]
        for request in requests
        if request.url.path.endswith("/batches/")
    ]
    assert calls.count(("POST", "/v1/imports/records/")) == 1
    assert batch_urls == FILE_URLS
    assert calls[-1] == ("PATCH", f"/v1/imports/records/{record_id}/finalise/")
    assert batch_file == tmp_path / f"import-record-{record_id}-batches.csv"
    with batch_file.open() as ledger:
        assert list(csv.DictReader(ledger)) == [
            {
                "import_record_id": str(record_id),
                "batch_id": str(batch_id),
                "file": f"https://store.blob.core.windows.net/files/part_{n}.jsonl",
                "status": "created",
            }
            for n, batch_id in enumerate(batch_ids, start=1)
        ]
