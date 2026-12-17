"""Tests for following an import's batches through its batch file."""

import csv
from pathlib import Path
from uuid import uuid7

import httpx2
import pytest
from pytest_httpx2 import HTTPXMock

from cli.check_import_batches import check_import_batches
from tests.cli.conftest import DEST_URL, local_client

RECORD_ID = str(uuid7())


def _write_batch_file(path: Path, statuses: list[str]) -> list[dict[str, str]]:
    """Write a batch file with one batch per status."""
    rows = [
        {
            "import_record_id": RECORD_ID,
            "batch_id": str(uuid7()),
            "file": f"https://store.blob.core.windows.net/files/part_{n}.jsonl",
            "status": status,
        }
        for n, status in enumerate(statuses, start=1)
    ]
    with path.open("w", newline="") as batch_file:
        writer = csv.DictWriter(batch_file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    return rows


def _mock_batch_status(
    httpx2_mock: HTTPXMock, row: dict[str, str], status: str
) -> None:
    """Stub the API's read of one batch."""
    httpx2_mock.add_response(
        method="GET",
        url=f"{DEST_URL}/imports/records/{RECORD_ID}/batches/{row['batch_id']}/",
        json={
            "id": row["batch_id"],
            "storage_url": row["file"],
            "import_record_id": RECORD_ID,
            "status": status,
        },
    )


def test_a_check_reads_unfinished_batches_until_one_is_in_progress(
    httpx2_mock: HTTPXMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Finished batches are not read again; batches after one in progress wait."""
    batch_file = tmp_path / "batches.csv"
    rows = _write_batch_file(batch_file, ["completed", "created", "created", "created"])
    _mock_batch_status(httpx2_mock, rows[1], "completed")
    _mock_batch_status(httpx2_mock, rows[2], "started")

    with local_client(DEST_URL) as client:
        check_import_batches(client, batch_file)

    with batch_file.open() as updated:
        assert list(csv.DictReader(updated)) == [
            row | {"status": status}
            for row, status in zip(
                rows, ["completed", "completed", "started", "created"], strict=True
            )
        ]
    output = capsys.readouterr().out
    assert "4 batches, 2 not finished" in output
    assert (
        f"Stopped at batch {rows[2]['batch_id']}, {rows[2]['file']}, still started"
        in (output)
    )


def test_failed_batches_are_listed_with_their_files(
    httpx2_mock: HTTPXMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Failed and partially failed batches are named; completed ones are not."""
    batch_file = tmp_path / "batches.csv"
    rows = _write_batch_file(batch_file, ["created", "created", "completed"])
    _mock_batch_status(httpx2_mock, rows[0], "failed")
    _mock_batch_status(httpx2_mock, rows[1], "partially_failed")

    with local_client(DEST_URL) as client:
        check_import_batches(client, batch_file)

    output = capsys.readouterr().out
    for row in rows[:2]:
        assert row["batch_id"] in output
        assert row["file"] in output
    assert rows[2]["batch_id"] not in output


def test_a_failed_read_keeps_the_statuses_read_before_it(
    httpx2_mock: HTTPXMock, tmp_path: Path
) -> None:
    """The next check then starts from the batch that failed, not the first."""
    batch_file = tmp_path / "batches.csv"
    rows = _write_batch_file(batch_file, ["created", "created"])
    _mock_batch_status(httpx2_mock, rows[0], "completed")
    httpx2_mock.add_response(
        method="GET",
        url=f"{DEST_URL}/imports/records/{RECORD_ID}/batches/{rows[1]['batch_id']}/",
        status_code=500,
        json={"detail": "Internal Server Error"},
    )

    with local_client(DEST_URL) as client, pytest.raises(httpx2.HTTPStatusError):
        check_import_batches(client, batch_file)

    with batch_file.open() as updated:
        assert [row["status"] for row in csv.DictReader(updated)] == [
            "completed",
            "created",
        ]


def test_status_reads_wait_longer_than_the_client_default(
    httpx2_mock: HTTPXMock, tmp_path: Path
) -> None:
    """The default gives up before a slow production status read finishes."""
    batch_file = tmp_path / "batches.csv"
    rows = _write_batch_file(batch_file, ["created"])
    _mock_batch_status(httpx2_mock, rows[0], "completed")

    with local_client(DEST_URL) as client:
        check_import_batches(client, batch_file)
        default_read_timeout = client.timeout.read

    (request,) = httpx2_mock.get_requests()
    assert request.extensions["timeout"]["read"] > default_read_timeout


def test_a_batch_file_with_no_batches_is_summarised(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Left by a run given no files."""
    batch_file = tmp_path / "batches.csv"
    batch_file.write_text("import_record_id,batch_id,file,status\n")

    with local_client(DEST_URL) as client:
        check_import_batches(client, batch_file)

    assert "0 batches, 0 not finished" in capsys.readouterr().out


@pytest.mark.parametrize(
    "content",
    [
        "https://store.blob.core.windows.net/files/part_1.jsonl?sig=s1\n",
        "import_record_id,batch_id,file,status,note\nr,b,f,created,mine\n",
        "",
    ],
)
def test_a_file_that_is_not_a_batch_file_is_refused_untouched(
    content: str, tmp_path: Path
) -> None:
    """Such as the URL file beside it: nothing is read or rewritten."""
    batch_file = tmp_path / "batches.csv"
    batch_file.write_text(content)

    with (
        local_client(DEST_URL) as client,
        pytest.raises(ValueError, match="not a batch file") as refused,
    ):
        check_import_batches(client, batch_file)

    assert batch_file.read_text() == content
    assert "sig=" not in str(refused.value)
