"""Tests for the import batch summary command."""

import runpy
import sys
from uuid import uuid7

import pytest
from pytest_httpx2 import HTTPXMock

from tests.cli.conftest import DEST_URL


def test_the_summary_is_printed_without_the_signed_url(
    httpx2_mock: HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The stored URL carries the signature, a read credential."""
    record_id, batch_id = uuid7(), uuid7()
    httpx2_mock.add_response(
        method="GET",
        url=f"{DEST_URL}/imports/records/{record_id}/batches/{batch_id}/summary/",
        json={
            "id": str(batch_id),
            "storage_url": "https://store.blob.core.windows.net/files/part_1.jsonl?sig=s1",
            "import_record_id": str(record_id),
            "import_batch_id": str(batch_id),
            "import_batch_status": "completed",
            "results": {"completed": 2},
            "failure_details": None,
        },
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "get_import_batch_summary",
            *("--url", DEST_URL),
            *("--import-record-id", str(record_id)),
            *("--import-batch-id", str(batch_id)),
        ],
    )

    monkeypatch.delitem(sys.modules, "cli.get_import_batch_summary", raising=False)
    runpy.run_module("cli.get_import_batch_summary", run_name="__main__")

    output = capsys.readouterr().out
    assert str(batch_id) in output
    assert "failure_details" in output
    assert "sig=" not in output
