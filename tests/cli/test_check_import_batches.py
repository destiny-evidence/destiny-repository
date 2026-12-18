"""Tests for following an import record's batches."""

import runpy
import sys
from uuid import uuid7

import pytest
from pytest_httpx2 import HTTPXMock

from app.core.config import Environment
from cli.check_import_batches import argument_parser, check_import_batches
from tests.cli.conftest import DEST_URL, local_client

RECORD_ID = uuid7()
FILE = "https://store.blob.core.windows.net/files/part_{}.jsonl"


def _mock_batches(httpx2_mock: HTTPXMock, statuses: list[str]) -> list[dict[str, str]]:
    """Stub the API's list of the record's batches, one per status."""
    batches = [
        {
            "id": str(uuid7()),
            "storage_url": f"{FILE.format(n)}?sig=s{n}",
            "import_record_id": str(RECORD_ID),
            "status": status,
        }
        for n, status in enumerate(statuses, start=1)
    ]
    httpx2_mock.add_response(
        method="GET",
        url=f"{DEST_URL}/imports/records/{RECORD_ID}/batches/",
        json=batches,
    )
    return batches


def test_statuses_are_summarised_with_the_unfinished_count(
    httpx2_mock: HTTPXMock, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every batch's status comes from the one list request."""
    _mock_batches(httpx2_mock, ["completed", "started", "failed", "created"])

    with local_client(DEST_URL) as client:
        check_import_batches(client, RECORD_ID)

    assert (
        "4 batches, 2 not finished: 1 completed, 1 started, 1 failed, 1 created"
        in capsys.readouterr().out
    )


def test_failed_batches_are_named_by_file_without_the_signature(
    httpx2_mock: HTTPXMock, capsys: pytest.CaptureFixture[str]
) -> None:
    """Failed and partially failed batches are named; completed ones are not."""
    batches = _mock_batches(httpx2_mock, ["failed", "partially_failed", "completed"])

    with local_client(DEST_URL) as client:
        check_import_batches(client, RECORD_ID)

    output = capsys.readouterr().out
    for n, batch in enumerate(batches[:2], start=1):
        assert f"{batch['status']}: batch {batch['id']}, {FILE.format(n)}\n" in output
    assert batches[2]["id"] not in output
    assert "sig=" not in output


def test_the_list_waits_longer_than_the_client_default(httpx2_mock: HTTPXMock) -> None:
    """The default gives up before a slow production status read finishes."""
    _mock_batches(httpx2_mock, ["completed"])

    with local_client(DEST_URL) as client:
        check_import_batches(client, RECORD_ID)
        default_read_timeout = client.timeout.read

    (request,) = httpx2_mock.get_requests()
    assert request.extensions["timeout"]["read"] > default_read_timeout


def test_a_record_with_no_batches_is_summarised(
    httpx2_mock: HTTPXMock, capsys: pytest.CaptureFixture[str]
) -> None:
    """Left by a run that stopped at its first file."""
    _mock_batches(httpx2_mock, [])

    with local_client(DEST_URL) as client:
        check_import_batches(client, RECORD_ID)

    assert "0 batches, 0 not finished" in capsys.readouterr().out


def test_a_named_file_is_reported_whatever_its_status(
    httpx2_mock: HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Through the command, as a stopped run prints it; a queued batch reads created."""
    batches = _mock_batches(httpx2_mock, ["failed", "created"])
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "check_import_batches",
            *("--url", DEST_URL),
            *("--import-record-id", str(RECORD_ID)),
            *("--file", FILE.format(2)),
        ],
    )

    monkeypatch.delitem(sys.modules, "cli.check_import_batches", raising=False)
    runpy.run_module("cli.check_import_batches", run_name="__main__")

    output = capsys.readouterr().out
    assert f"created: batch {batches[1]['id']}, {FILE.format(2)}\n" in output
    assert batches[0]["id"] not in output


def test_a_named_file_without_a_batch_says_so(
    httpx2_mock: HTTPXMock, capsys: pytest.CaptureFixture[str]
) -> None:
    """What the check prints for a file the server never saved."""
    _mock_batches(httpx2_mock, ["completed"])

    with local_client(DEST_URL) as client:
        check_import_batches(client, RECORD_ID, FILE.format(9))

    assert f"No batch for {FILE.format(9)}\n" in capsys.readouterr().out


def test_a_named_file_is_compared_as_the_api_stores_it() -> None:
    """A name written differently must not read as a file with no batch."""
    named = FILE.format(1).replace("store.", "Store.", 1) + "?sig=s1"

    parsed = argument_parser().parse_args(
        [
            *("--env", Environment.LOCAL.value),
            *("--import-record-id", str(RECORD_ID)),
            *("--file", named),
        ]
    )

    assert parsed.file == FILE.format(1)
